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
MAX_CUSTOM_SELECTED = 5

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

# Rapid-rise / breakout catalyst patterns (regex -> (weight, label))
POSITIVE_CATALYST_PATTERNS: List[Tuple[str, float, str]] = [
    (r"\b(bags\s+order|wins\s+order|order\s+win|loa\s+received|mega\s+order|order\s+book\s+surges|contract\s+win)\b", 0.85, "Major order/contract win"),
    (r"\b(guidance\s+hiked|raises\s+guidance|hikes\s+fy\d+\s+guidance|strong\s+outlook|upward\s+revision)\b", 0.85, "Management guidance upgrade"),
    (r"\b(pat\s+surges|profit\s+jumps|net\s+profit\s+doubles|record\s+pat|record\s+revenue|earnings\s+beat|blowout\s+q[1-4])\b", 0.80, "Strong earnings beat / PAT surge"),
    (r"\b(upper\s+circuit|breakout|52-week\s+high|all-time\s+high|multi-year\s+high|surges\s+\d+%|jumps\s+\d+%)\b", 0.72, "Momentum & price breakout"),
    (r"\b(fii\s+buying|bulk\s+deal\s+buy|block\s+deal\s+buy|institutional\s+buying|mutual\s+fund\s+buys)\b", 0.75, "Institutional / bulk accumulation"),
    (r"\b(rating\s+upgrade|upgrades\s+to\s+buy|target\s+hiked|initiates\s+with\s+buy|outperform)\b", 0.68, "Brokerage / credit rating upgrade"),
    (r"\b(debt\s+free|net\s+cash|buyback|bonus\s+issue|stock\s+split|pli\s+approval|capacity\s+expansion)\b", 0.62, "Balance-sheet / expansion catalyst"),
]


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


@dataclass
class StockProfile:
    symbol: str
    yf_ticker: str
    name: str
    sector: str
    cohort: str            # TOP_25_WINNER, HIGH_CAGR_WINNER, WEALTH_DESTROYER, LAGGARD_10Y_LOW, CUSTOM_DEMAT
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


# ---------------------------------------------------------------------------
# 1. HISTORICAL EVENT ARCHIVE (2015–2026 FROM VERIFIED REPORTS)
# ---------------------------------------------------------------------------
HISTORICAL_EVENTS: List[HistoricalEvent] = [
    # 2015
    HistoricalEvent(2015, "Q1 2015", "RBI Surprise Repo Cuts (8.00% to 7.50%)", "POLICY_RATE_BUDGET", 0.55, 0.65, ["Financial Services", "Private Banking"], ["CHOLAFIN", "YESBANK"], "Lower borrowing costs for NBFCs and banks."),
    HistoricalEvent(2015, "Mar 2015", "2015 Telecom Spectrum Auction Debt", "GOVERNANCE_DEBT", -0.75, 0.80, ["Telecom"], ["IDEA"], "Heavy spectrum debt burdens telecom operators."),
    HistoricalEvent(2015, "Aug 2015", "Bandhan Bank Launches Universal Banking", "CAPEX_ORDER_QIP", 0.60, 0.65, ["Private Banking"], ["BANDHANBNK"], "Transition from MFI to scheduled commercial bank."),
    HistoricalEvent(2015, "Nov-Dec 2015", "Crude Oil <$40/bbl & RBI Asset Quality Review (AQR)", "MACRO_SHOCK", -0.20, 0.75, ["Commodity Chemicals", "Private Banking", "Infrastructure & Power"], ["DEEPAKNTR", "TANFACIND", "YESBANK"], "Lower feedstock costs for chemicals; AQR exposes stressed loans."),

    # 2016
    HistoricalEvent(2016, "11 May 2016", "Insolvency and Bankruptcy Code (IBC) Enacted", "REGULATORY_TAX", -0.65, 0.85, ["Financial Services", "Telecom", "Shipbuilding"], ["IDEA"], "Time-bound insolvency resolution extinguishes distressed equity."),
    HistoricalEvent(2016, "5 Sep 2016", "Reliance Jio Commercial Launch & Tariff War", "MACRO_SHOCK", -0.85, 0.95, ["Telecom"], ["IDEA"], "Sharp ARPU collapse hits incumbent telecoms."),
    HistoricalEvent(2016, "8-11 Nov 2016", "Demonetisation & 10Y Multibagger Base Window", "POLICY_RATE_BUDGET", 0.45, 0.80, ["Financial Services", "Jewellery", "Distilleries"], ["CHOICEIN", "THANGAMAYL", "RADICO", "PTCIL", "WAAREERTL", "CUPID"], "Formalization & SIP surge; start of 10Y compounding window."),

    # 2017
    HistoricalEvent(2017, "1 Jul 2017", "Nationwide GST Rollout", "REGULATORY_TAX", 0.65, 0.85, ["Cables", "Metals & Mining", "Consumer Electronics", "Garments & Apparel"], ["KEI", "GRAVITA", "PGEL", "PGIL"], "Formalization shifts share from unorganized to organized players."),
    HistoricalEvent(2017, "6 Oct 2017", "SEBI Mutual Fund Scheme Categorisation", "REGULATORY_TAX", 0.40, 0.70, ["Cables", "Distilleries", "Heavy Electrical Equipment"], ["KEI", "RADICO", "GVT&D", "TDPOWERSYS"], "Strict market-cap buckets channel flows into mid/small caps."),

    # 2018
    HistoricalEvent(2018, "1 Feb 2018", "10% LTCG Tax Reintroduced", "REGULATORY_TAX", -0.35, 0.65, ["All"], [], "Profit-booking pressure on equity gains."),
    HistoricalEvent(2018, "Sep 2018", "IL&FS Liquidity Freeze & YES Bank CEO Exit", "GOVERNANCE_DEBT", -0.85, 0.90, ["Financial Services", "Private Banking", "Infrastructure & Power"], ["YESBANK", "CHOLAFIN"], "NBFC funding crunch & bank NPA/governance crisis."),

    # 2019
    HistoricalEvent(2019, "25 Jan 2019", "Essel Group Promoter Pledge Crisis at ZEEL", "GOVERNANCE_DEBT", -0.85, 0.85, ["Media & Broadcasting"], ["ZEEL"], "Promoter share pledges trigger sharp de-rating."),
    HistoricalEvent(2019, "20 Sep 2019", "Corporate Tax Cut (30% to 22% / 15% Mfg)", "POLICY_RATE_BUDGET", 0.80, 0.90, ["Distilleries", "Media & Entertainment", "Cables", "Metals & Mining"], ["RADICO", "TIPSMUSIC", "KEI", "GRAVITA", "JSL"], "Structural boost to domestic PAT and ROE."),
    HistoricalEvent(2019, "24 Oct 2019", "Supreme Court AGR Verdict on Telecom", "REGULATORY_TAX", -0.90, 0.95, ["Telecom"], ["IDEA"], "Massive statutory dues burden telecom balance sheets."),

    # 2020
    HistoricalEvent(2020, "5-25 Mar 2020", "YES Bank Moratorium & COVID-19 Lockdown", "MACRO_SHOCK", -0.75, 0.90, ["Media & Multiplexes", "Private Banking"], ["PVRINOX", "YESBANK"], "Lockdowns halt multiplexes/retail; YES Bank diluted in rescue."),
    HistoricalEvent(2020, "May-Nov 2020", "Atmanirbhar Bharat & 10-Sector PLI Schemes", "CAPEX_ORDER_QIP", 0.75, 0.85, ["Castings & Forgings", "Consumer Electronics", "Automobiles"], ["PTCIL", "PGEL", "OLECTRA"], "Defence indigenization and PLI spur capex and ODM scaling."),

    # 2021
    HistoricalEvent(2021, "Feb-Aug 2021", "Capex Surge & Steel/Iron-Ore Supercycle", "CAPEX_ORDER_QIP", 0.80, 0.85, ["Mining (Industrial Minerals)", "Iron & Steel Products", "Cables"], ["LLOYDSME", "JSL", "WELCORP", "KEI", "USHAMART"], "Mining ramp-up and capex drive multi-fold EBITDA expansion."),
    HistoricalEvent(2021, "15 Sep 2021", "Telecom Relief Package & 4-Year Moratorium", "POLICY_RATE_BUDGET", 0.45, 0.70, ["Telecom"], ["IDEA"], "Defers near-term cash outflows without erasing total debt."),

    # 2022
    HistoricalEvent(2022, "Feb-May 2022", "Russia-Ukraine War, Crude >$125 & RBI Rate Hikes", "MACRO_SHOCK", -0.35, 0.80, ["Power", "IT Services"], ["ADANIPOWER", "ADANIENSOL", "INFY", "TCS"], "Global energy/tariff spikes vs rate tightening and IT valuation pressure."),
    HistoricalEvent(2022, "Jul-Oct 2022", "YES Bank ARC Bad-Loan Transfer & Tips Demerger", "CAPEX_ORDER_QIP", 0.70, 0.75, ["Private Banking", "Media & Entertainment"], ["YESBANK", "TIPSMUSIC"], "Stressed loan cleanup at YES Bank; pure-play music IP at Tips."),

    # 2023
    HistoricalEvent(2023, "24 Jan 2023", "Hindenburg Report & Subsequent GQG Recovery", "GOVERNANCE_DEBT", -0.55, 0.85, ["Power"], ["ADANIPOWER", "ADANIENSOL"], "Sharp initial drawdown followed by deleveraging and institutional backing."),
    HistoricalEvent(2023, "Jun 2023", "Power Ministry Market Coupling Directive for IEX", "REGULATORY_TAX", -0.75, 0.85, ["Power Exchange"], ["IEX"], "Threatens exchange market share and valuation multiple."),
    HistoricalEvent(2023, "16 Oct 2023", "MCX Goes Live on TCS Derivatives Platform", "CAPEX_ORDER_QIP", 0.80, 0.80, ["Financial Services"], ["MCX"], "Eliminates legacy software royalty drag and unlocks operating leverage."),

    # 2024
    HistoricalEvent(2024, "22 Jan 2024", "Sony Terminates $10 Bn ZEEL Merger", "GOVERNANCE_DEBT", -0.85, 0.85, ["Media & Broadcasting"], ["ZEEL"], "Merger collapse triggers ~33% drop and de-rating."),
    HistoricalEvent(2024, "1 Feb & 23 Jul 2024", "Interim/Full Budgets: Capex, PM Surya Ghar & CGT/STT Hike", "REGULATORY_TAX", 0.15, 0.80, ["Electrical Equipment", "Heavy Electrical Equipment", "Cables", "Financial Services"], ["WAAREERTL", "GVT&D", "KEI", "MCX"], "Solar/T&D capex tailwinds offset by higher capital gains & F&O STT."),
    HistoricalEvent(2024, "4 Jun 2024", "Lok Sabha Election Verdict Volatility", "MACRO_SHOCK", -0.30, 0.70, ["Power", "Fertilisers"], ["ADANIPOWER", "ADANIENSOL", "FACT"], "Sharp single-day election shock quickly absorbed on policy continuity."),
    HistoricalEvent(2024, "Oct-Nov 2024", "FII Outflows, MFI Stress & Adani US DoJ Volatility", "MACRO_SHOCK", -0.50, 0.80, ["Private Banking", "Power"], ["BANDHANBNK", "SPANDANA", "ADANIPOWER", "ADANIENSOL"], "MFI delinquency spikes and legal/flow headwinds."),
    HistoricalEvent(2024, "Q4 CY24", "Record >₹1.3 Lakh Cr QIP Capital-Raising Wave", "CAPEX_ORDER_QIP", 0.70, 0.80, ["Castings & Forgings", "Power", "Cables", "Metals & Mining"], ["PTCIL", "ADANIENSOL", "KEI", "GRAVITA", "LLOYDSME", "PGEL"], "Growth equity strengthens balance sheets and funds capacity."),

    # 2025
    HistoricalEvent(2025, "1 Feb & 7 Feb 2025", "Budget ₹12L Tax Rebate & RBI Rate Cut Cycle Begins", "POLICY_RATE_BUDGET", 0.70, 0.85, ["Financial Services", "Consumer Electronics", "Heavy Electrical Equipment"], ["CHOLAFIN", "PGEL", "GVT&D", "PTCIL"], "Lower rates and consumption boost support NBFCs, durables, and capex."),
    HistoricalEvent(2025, "2 Apr 2025", "US Reciprocal Tariffs & Global Trade Volatility", "MACRO_SHOCK", -0.40, 0.75, ["IT Services", "Garments & Apparel", "Commodity Chemicals"], ["TCS", "INFY", "LTIM", "TATAELXSI", "PGIL", "DEEPAKNTR"], "Trade friction weighs on export/IT sentiment while spurring supply-chain shifts."),
    HistoricalEvent(2025, "Apr 2025", "SEBI Interim Order on Gensol Engineering", "GOVERNANCE_DEBT", -0.95, 0.90, ["Renewable EPC"], [], "Fund-diversion & rating-letter probes cause -97% collapse."),
    HistoricalEvent(2025, "May 2025", "GoI Converts ₹36,950 Cr Vi Dues & SMBC 20% Stake in YES Bank", "CAPEX_ORDER_QIP", 0.45, 0.80, ["Telecom", "Private Banking"], ["IDEA", "YESBANK"], "Strategic bank entry aids YES Bank; Vi still carries heavy legacy debt."),
    HistoricalEvent(2025, "Jul 2025", "CERC Market Coupling Order Hits IEX", "REGULATORY_TAX", -0.80, 0.85, ["Power Exchange"], ["IEX"], "Single-day ~29% drop on DAM coupling timeline."),
    HistoricalEvent(2025, "Sep 2025", "GST 2.0 Rate Cuts on Durables/Autos", "POLICY_RATE_BUDGET", 0.65, 0.75, ["Consumer Electronics", "Financial Services"], ["PGEL", "WHIRLPOOL", "CHOLAFIN"], "Lower GST slabs support festive volume demand."),

    # 2026
    HistoricalEvent(2026, "1 Feb & 1 Apr 2026", "Budget 2026-27 Capex vs STT Hike (0.05% Fut / 0.15% Opt)", "REGULATORY_TAX", -0.10, 0.85, ["Financial Services", "Heavy Electrical Equipment", "Cables", "Power"], ["MCX", "CHOICEIN", "GVT&D", "KEI", "ADANIENSOL", "PTCIL"], "Higher F&O STT pressures trading volumes; public capex aids T&D/defence."),
    HistoricalEvent(2026, "27 Feb-8 Apr 2026", "West Asia Conflict Drawdown & Ceasefire Rebound", "MACRO_SHOCK", -0.15, 0.85, ["All"], [], "Sharp March sell-off followed by strong April ceasefire bounce."),
    HistoricalEvent(2026, "29 May & 11 Nov 2026", "MSCI Semi-Annual Rebalancings & Passive Flows", "MACRO_SHOCK", -0.15, 0.75, ["All"], ["INFY", "TCS", "CHOLAFIN", "JSL", "PTCIL", "GVT&D", "LLOYDSME"], "Closing-session block volatility and institutional rotation."),
    HistoricalEvent(2026, "Jun-Aug 2026", "RBI 5.25% Repo Hold, 7.8% Q1 FY27 GDP & 19.3% Credit Growth", "POLICY_RATE_BUDGET", 0.65, 0.80, ["Financial Services", "Private Banking"], ["CHOLAFIN", "YESBANK", "BANDHANBNK", "AUTHUM"], "Strong macro growth and credit expansion support lenders."),
    HistoricalEvent(2026, "Sep-Oct 2026", "Crude Rebound, 4.8% CPI & Rupee >88.5/USD", "MACRO_SHOCK", -0.20, 0.75, ["IT Services", "Commodity Chemicals"], ["TCS", "INFY", "LTIM", "DEEPAKNTR", "TANFACIND"], "INR depreciation aids IT translation; crude/input costs pressure chemicals."),
]


# ---------------------------------------------------------------------------
# 2. COMPENDIUM EQUITY UNIVERSE (2016–2026) — FULL POOL FOR TOP 20 & SURGE RADAR
# ---------------------------------------------------------------------------
COMPENDIUM_STOCKS: List[StockProfile] = [
    StockProfile("PTCIL", "PTCIL.NS", "PTC Industries", "Castings & Forgings", "TOP_25_WINNER", 24100.0, 36000.0, 22.0, 80.0, 80.8, 0.65, 0.75, 0.90, 0.10, False,
                 ["Q2 FY27 rev ₹224.32 Cr (+80% YoY), PAT ₹33.28 Cr; CWIP ₹460.04 Cr", "Scaling vacuum-arc remelting & aerospace titanium casting in Lucknow"],
                 ["277.7x 10Y multiple (76% CAGR)", "Acquired Trac Precision Solutions & OEM deals with Safran/Dassault"]),
    StockProfile("WAAREERTL", "WAAREERTL.NS", "Waaree Renewable Technologies", "Electrical Equipment", "TOP_25_WINNER", 753.1, 7850.0, 48.0, 36.5, -30.0, -0.25, 0.70, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,057.84 Cr (+36.5% YoY), PAT ₹81.48 Cr (-30% YoY on mix)", "120-MWp solar EPC win (+14% jump)"],
                 ["171.2x 10Y multiple (67% CAGR)", "3.48+ GWp solar EPC order book & 1:5 split"]),
    StockProfile("CUPID", "CUPID.NS", "Cupid", "Personal Care", "TOP_25_WINNER", 384.8, 60600.0, 28.0, 122.5, 135.1, 0.85, 0.80, 0.75, 0.10, False,
                 ["Q2 FY27 rev ₹188 Cr (+122.5% YoY), PAT ₹56.2 Cr (+135.1% YoY, 30% margin)", "Hiked FY27 guidance +47% to ₹800-880 Cr rev & ₹250-275 Cr PAT; V2 Retail & Style Baazar tie-ups"],
                 ["152.1x 10Y multiple (65% CAGR)", "Palava FMCG/diagnostics expansion (+770M condom capacity)"]),
    StockProfile("TIPSMUSIC", "TIPSMUSIC.NS", "Tips Music", "Media & Entertainment", "TOP_25_WINNER", 785.55, 10050.0, 55.0, 35.0, 24.0, 0.75, 0.95, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹120.1 Cr (+35% YoY), EBITDA margin 71%, PAT ₹65.7 Cr (+24% YoY)", "₹6.50/sh interim dividend & ₹45.1 Cr buyback completed; ₹71 Cr H1 content spend"],
                 ["139.8x 10Y multiple (64% CAGR)", "Pure-play music IP after 2022 film demerger"]),
    StockProfile("TANFACIND", "TANFACIND.BO", "Tanfac Industries", "Commodity Chemicals", "TOP_25_WINNER", 3376.85, 3380.0, 26.0, 36.6, 10.6, -0.20, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 record rev ₹230 Cr (+36.6% YoY), PAT ₹19 Cr (+10.6% YoY); gross margin 32.5% vs 39%", "Solar DHF capacity +25% to 25,000 MTPA; ₹360 Cr HFC-32 plant 90% done; FY27 rev outlook 35-40%"],
                 ["106.9x 10Y multiple (60% CAGR)", "HF doubling to 29,700 MTPA & downstream fluorine capex"]),
    StockProfile("LLOYDSME", "LLOYDSME.NS", "Lloyds Metals and Energy", "Mining (Industrial Minerals)", "TOP_25_WINNER", 1812.9, 96000.0, 38.0, 54.1, 80.3, 0.55, 0.85, 0.75, 0.25, False,
                 ["Q2 FY27 total income ₹5,712.06 Cr (+54.1% YoY, -23.7% QoQ), PAT ₹1,023.24 Cr (+80.3% YoY)", "Record H1 FY27 rev ₹13,194.8 Cr & PAT ₹2,757.1 Cr; Surjagarh mining & pellet ramp-up"],
                 ["96.7x 10Y multiple (58% CAGR)", "Surjagarh expansion & net-debt-free turnaround"]),
    StockProfile("CHOICEIN", "CHOICEIN.NS", "Choice International", "Financial Services", "TOP_25_WINNER", 734.35, 14800.0, 22.0, 17.2, 21.4, 0.45, 0.65, 0.80, 0.35, False,
                 ["Q2 FY27 rev ₹339.4 Cr (+17.2% YoY), EBITDA margin 33.2%, PAT ₹68.5 Cr (+21.4% YoY)", "Wealth AUM >₹12,500 Cr & govt advisory cushion April 2026 F&O STT hike"],
                 ["63.3x 10Y multiple (51% CAGR)", "1:1 bonus & multi-vertical wealth/NBFC/advisory scale"]),
    StockProfile("PICCADIL", "PICCADIL.BO", "Piccadily Agro Industries", "Distilleries", "TOP_25_WINNER", 592.5, 5600.0, 24.0, 24.8, 31.2, 0.55, 0.70, 0.75, 0.25, False,
                 ["Q2 FY27 rev +24.8% YoY, EBITDA margin 23.9%, PAT ₹36.9 Cr (+31.2% YoY)", "Indri single-malt export/domestic demand & malt maturation expansion"],
                 ["59.2x 10Y multiple (50% CAGR)", "Premium alcobev & distillery expansion"]),
    StockProfile("GRWRHITECH", "GRWRHITECH.NS", "Garware Hi-Tech Films", "Industrial Plastic Products", "TOP_25_WINNER", 7729.0, 17950.0, 27.0, 14.6, 18.9, 0.50, 0.80, 0.85, 0.20, False,
                 ["Q2 FY27 rev ₹642.5 Cr (+14.6% YoY), EBITDA margin 23%, PAT ₹98.4 Cr (+18.9% YoY)", "PPF & solar-control films >80% of specialty revenue; US/EU export traction"],
                 ["58.2x 10Y multiple (50% CAGR)", "Waluj TPU extrusion line & high-margin specialty films"]),
    StockProfile("BBOX", "BBOX.NS", "Black Box", "IT-Enabled Services", "TOP_25_WINNER", 883.8, 14900.0, 18.0, 4.1, 29.4, 0.45, 0.65, 0.75, 0.15, False,
                 ["Q2 FY27 rev ₹1,612 Cr (+4.1% YoY), EBITDA margin 9.3% (+110 bps YoY), PAT ₹58.6 Cr (+29.4% YoY)", "AI data-center networking & digital workplace deals in US/India"],
                 ["49.5x 10Y multiple (48% CAGR)", "Margin expansion via legacy contract pruning"]),
    StockProfile("THANGAMAYL", "THANGAMAYL.NS", "Thangamayil Jewellery", "Jewellery", "TOP_25_WINNER", 4277.1, 11750.0, 17.0, 26.4, 34.8, 0.40, 0.60, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,428 Cr (+26.4% YoY), PAT ₹47.2 Cr (+34.8% YoY)", "Higher gold prices, studded mix & Tier-2/3 Tamil Nadu store additions"],
                 ["44.0x 10Y multiple (46% CAGR)", "Organized regional jewellery formalization"]),
    StockProfile("OLECTRA", "OLECTRA.NS", "Olectra Greentech", "Automobiles", "TOP_25_WINNER", 1044.65, 8580.0, 19.0, 4.6, 6.8, 0.50, 0.65, 0.75, 0.25, False,
                 ["Q2 FY27 rev ₹687 Cr (+4.6% YoY, +19.4% QoQ), PAT ₹52.94 Cr (+6.8% YoY, +104% QoQ)", "H1 FY27 rev ₹1,262.5 Cr; 759 e-buses delivered & insulators +37.3% YoY"],
                 ["43.1x 10Y multiple (46% CAGR)", "Seetharampur greenfield EV plant & 10,000+ e-bus order book"]),
    StockProfile("ADANIPOWER", "ADANIPOWER.NS", "Adani Power", "Power", "TOP_25_WINNER", 207.9, 401000.0, 25.0, 18.5, 141.5, 0.65, 0.75, 0.65, 0.25, False,
                 ["FY26 rev ₹57,865 Cr, PAT ₹12,971 Cr; Q2 FY27 continuing EBITDA ₹6,320.97 Cr (+18.5% YoY), PAT ₹7,019.32 Cr (+141.5% YoY)", "Upgraded to AA credit rating in 2026; ₹2,422.25 Cr prior-period PPA recognition & finance cost down 9.7% YoY"],
                 ["41.4x 10Y multiple (45% CAGR)", "1:5 split (Sep 2025), NCLT power acquisitions & tariff recoveries"]),
    StockProfile("GRAVITA", "GRAVITA.NS", "Gravita India", "Metals & Mining", "TOP_25_WINNER", 1524.9, 11250.0, 26.0, 14.2, 24.1, 0.60, 0.85, 0.85, 0.20, False,
                 ["FY26 rev ₹4,342.20 Cr (+9.1%), PAT ₹378.33 Cr (+20.9%); Q2 FY27 rev ₹1,184 Cr (+14.2% YoY), PAT ₹89.4 Cr (+24.1% YoY)", "5th straight year of FY26 net-margin expansion (8.71%); new Li-ion/rubber recycling lines"],
                 ["39.8x 10Y multiple (45% CAGR)", "Net-debt-free & 700,000+ MTPA global recycling roadmap"]),
    StockProfile("PGEL", "PGEL.NS", "PG Electroplast", "Consumer Electronics", "TOP_25_WINNER", 573.3, 16300.0, 22.0, 21.0, 78.5, 0.65, 0.70, 0.80, 0.20, False,
                 ["FY26 PAT ₹123.67 Cr (+46%, margin +269 bps to 8.21%); Q2 FY27 rev ₹812.5 Cr (+21% YoY), PAT ₹34.8 Cr (+78.5% YoY)", "Backward integration into AC controllers/heat exchangers & JV TV/WM scaling"],
                 ["39.8x 10Y multiple (45% CAGR)", "1:10 split (Jul 2024), ₹1,500 Cr QIP & GST 2.0 AC rate cut"]),
    StockProfile("PGIL", "PGIL.NS", "Pearl Global Industries", "Garments & Apparel", "TOP_25_WINNER", 1375.2, 6350.0, 20.0, 11.8, 15.6, 0.35, 0.70, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹1,346 Cr (+11.8% YoY), EBITDA margin 9.0%, PAT ₹64.2 Cr (+15.6% YoY)", "China+1 & Bangladesh vendor consolidation across India, Vietnam, Indonesia, Guatemala"],
                 ["37.7x 10Y multiple (44% CAGR)", "Multi-country apparel manufacturing footprint"]),
    StockProfile("RADICO", "RADICO.NS", "Radico Khaitan", "Distilleries", "TOP_25_WINNER", 4638.2, 62200.0, 16.0, 7.0, 25.0, 0.70, 0.70, 0.85, 0.30, False,
                 ["Q2 FY27 rev ₹1,746 Cr (+7% YoY), EBITDA margin 20.4% (+462 bps YoY), EPS ₹17.25", "Raised FY27 Prestige & Above volume guidance to 30% (Q2 P&A +36% YoY, vodka +49% YoY)"],
                 ["37.1x 10Y multiple (44% CAGR)", "Sitapur grain distillery & luxury spirits premiumization"]),
    StockProfile("TILAKNAGAR", "TI.NS", "Tilaknagar Industries", "Distilleries", "TOP_25_WINNER", 516.2, 10050.0, 23.0, 11.5, 19.2, 0.45, 0.90, 0.80, 0.30, False,
                 ["Q2 FY27 rev ₹418.2 Cr (+11.5% YoY), EBITDA margin 17.8%, PAT ₹61.4 Cr (+19.2% YoY)", "Net-cash balance sheet & super-premium brandy/whisky rollouts in South India"],
                 ["36.6x 10Y multiple (43% CAGR)", "Debt-free turnaround on Mansion House Brandy"]),
    StockProfile("FACT", "FACT.NS", "Fertilisers & Chemicals Travancore", "Fertilisers", "TOP_25_WINNER", 801.9, 51800.0, 18.0, 8.4, 15.0, 0.30, 0.75, 0.65, 0.45, False,
                 ["Q2 FY27 rev ₹1,685 Cr (+8.4% YoY), PAT ₹112.4 Cr", "Kharif/Rabi fertiliser subsidy flow; PSU board governance scrutiny"],
                 ["35.4x 10Y multiple (43% CAGR)", "Fertiliser capex & subsidy cycle"]),
    StockProfile("TDPOWERSYS", "TDPOWERSYS.NS", "TD Power Systems", "Heavy Electrical Equipment", "TOP_25_WINNER", 442.0, 6900.0, 29.0, 19.2, 26.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹364.5 Cr (+19.2% YoY), PAT ₹48.6 Cr (+26.4% YoY)", "Strong US/European data-center & gas-engine generator export orders"],
                 ["34.2x 10Y multiple", "Net-cash balance sheet & global OEM generator expansion"]),
    StockProfile("USHAMART", "USHAMART.NS", "Usha Martin", "Iron & Steel Products", "TOP_25_WINNER", 395.0, 12050.0, 24.0, 6.4, 14.0, 0.45, 0.85, 0.82, 0.15, False,
                 ["Q2 FY27 rev ₹948 Cr (+6.4% YoY), EBITDA ₹176.2 Cr (18.6% margin), PAT ₹118.5 Cr", "Ranchi & Thailand specialty wire-rope expansion"],
                 ["33.5x 10Y multiple", "Divested steel business to deleverage & pivot to high-margin wire ropes"]),
    StockProfile("GVT&D", "GVT&D.NS", "GE Vernova T&D India", "Heavy Electrical Equipment", "TOP_25_WINNER", 4150.0, 106249.0, 77.0, 31.8, 44.0, 0.75, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹2,027 Cr (+31.8% YoY), EBITDA margin 27.1% (+130 bps YoY), PAT ₹431.4 Cr (+44% YoY)", "Q2 orders +51% YoY to ₹2,438 Cr; backlog ₹21,440 Cr + HVDC L1 + ₹1,000 Cr capex (+6.2% post-results)"],
                 ["30% 10Y CAGR (77% ROCE)", "Net-cash status & 765-kV/HVDC grid boom"]),
    StockProfile("KEI", "KEI.NS", "KEI Industries", "Cables", "TOP_25_WINNER", 4135.7, 37400.0, 24.0, 20.3, 25.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["FY26 rev ₹11,906.32 Cr (+21.4%), PAT ₹918.43 Cr (+31.9%); Q2 FY27 rev ₹2,742 Cr (+20.3% YoY), PAT ₹194.2 Cr (+25.4% YoY)", "EHV/HT/LT cable & solar demand + Sanand greenfield ramp-up"],
                 ["32.3x 10Y multiple (42% CAGR)", "₹2,000 Cr QIP & >₹1,600 Cr net cash"]),
    StockProfile("ADANIENSOL", "ADANIENSOL.NS", "Adani Energy Solutions", "Power", "TOP_25_WINNER", 1434.1, 172000.0, 16.0, 51.0, 145.0, 0.70, 0.55, 0.65, 0.25, False,
                 ["Q2 FY27 total income ₹10,239 Cr (+51% YoY), EBITDA ₹3,548 Cr (+67% YoY), PAT ₹1,364 Cr (+145% YoY)", "Order book ~₹87,000 Cr (Vizag & Satara wins), 2.5 GW MSEDCL RTC deal & ~15M smart meters"],
                 ["31.9x 10Y multiple (41% CAGR)", "$1B QIP (2024) & ₹25,000 Cr Bhadla-Fatehpur HVDC win"]),
    StockProfile("SAREGAMA", "SAREGAMA.NS", "Saregama India", "Media & Entertainment", "TOP_25_WINNER", 518.0, 9980.0, 24.0, 15.1, 14.8, 0.50, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹278.4 Cr (+15.1% YoY), PAT ₹51.8 Cr (+14.8% YoY)", "Expanding live events & regional music IP catalog"],
                 ["30.5x 10Y multiple", "Digital music streaming & Carvaan monetization"]),
    StockProfile("WELCORP", "WELCORP.NS", "Welspun Corp", "Iron & Steel Products", "TOP_25_WINNER", 2155.9, 56500.0, 20.0, 17.8, 22.4, 0.45, 0.75, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹3,890 Cr (+17.8% YoY), EBITDA ₹482 Cr, PAT ₹312 Cr (+22.4% YoY)", "US/Saudi line-pipe execution & Sintex plastic pipe scaling"],
                 ["29.3x 10Y multiple (40% CAGR)", "Pipeline order book & Sintex expansion"]),

    # Additional High-CAGR Winners
    StockProfile("MCX", "MCX.NS", "Multi Commodity Exchange", "Financial Services", "HIGH_CAGR_WINNER", 4112.0, 104860.0, 71.0, 113.7, 130.2, 0.80, 0.90, 0.80, 0.55, False,
                 ["Q2 FY27 operating income ₹799.66 Cr (+113.7% YoY), PAT ₹454.57 Cr (+130.2% YoY); H1 PAT ₹868.01 Cr", "Bullion & energy derivatives surge; Apr 2026 F&O STT hike (0.05% fut / 0.15% opt) caused ~7% Nov profit-booking"],
                 ["32% 10Y CAGR (71% ROCE)", "Oct 2023 TCS platform migration removed legacy fee drag"]),
    StockProfile("DEEPAKNTR", "DEEPAKNTR.NS", "Deepak Nitrite", "Commodity Chemicals", "HIGH_CAGR_WINNER", 1601.0, 21837.0, 11.0, 61.0, 235.0, 0.75, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹3,091 Cr (+61% YoY), EBITDA ₹643 Cr (+187% YoY, 20.8% margin), PAT ₹398 Cr (+235% YoY)", "Sharp rebound after FY26 PAT dip; phenolics H1 rev ₹4,066 Cr & EBIT ₹933 Cr on backward integration"],
                 ["31% 10Y CAGR", "Crude/feedstock swings & phenolics expansion"]),
    StockProfile("CHOLAFIN", "CHOLAFIN.NS", "Cholamandalam Inv. & Finance", "Financial Services", "HIGH_CAGR_WINNER", 1724.0, 147880.0, 10.0, 23.4, 40.6, 0.55, 0.70, 0.85, 0.20, False,
                 ["Q2 FY27 AUM ₹2,68,009 Cr (+25% YoY), total income ₹9,394.51 Cr (+23.4% YoY), PAT ₹1,630.34 Cr (+40.6% YoY)", "Q2 disbursements +47% YoY to ₹35,872 Cr, CAR 20.62%, GNPA 4.44%, CCD converted & ₹5,000 Cr QIP planned"],
                 ["26% 10Y CAGR", "Crossed ₹2L Cr AUM in FY26 & diversified loan book"]),
    StockProfile("JSL", "JSL.NS", "Jindal Stainless", "Iron & Steel Products", "HIGH_CAGR_WINNER", 712.0, 58657.0, 19.0, 6.5, 14.8, 0.40, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹10,412 Cr (+6.5% YoY), EBITDA ₹1,284 Cr, PAT ₹642 Cr (+14.8% YoY)", "Domestic infra & railway stainless demand; Rabirun/Chromeni integration"],
                 ["34% 10Y CAGR", "Jajpur 3 MTPA melt capacity & deleveraging"]),
    StockProfile("SHILCHAR", "SHILCHAR.BO", "Shilchar Technologies", "Heavy Electrical Equipment", "HIGH_CAGR_WINNER", 3259.0, 3728.0, 51.0, 38.2, 41.5, 0.65, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹184.6 Cr (+38.2% YoY), PAT ₹44.8 Cr (+41.5% YoY)", ">30% operating margins on export solar/inverter transformer demand"],
                 ["36% 10Y CAGR (51% ROCE)", "7,500 MVA capacity & 1:1 bonus"]),

    # Wealth Destroyers & Laggards
    StockProfile("IDEA", "IDEA.NS", "Vodafone Idea", "Telecom", "WEALTH_DESTROYER", 8.5, 61000.0, -15.0, 6.15, -59.2, -0.35, -0.85, 0.35, 0.70, True,
                 ["Q2 FY27 rev ₹11,884 Cr (+6.15% YoY), EBITDA ₹4,519 Cr (-3.52% YoY), net loss widened to -₹5,975 Cr vs -₹3,754 Cr Q1", "~₹6,000 Cr of ₹13,200 Cr capex executed, ₹4,000 Cr raised, ₹25,000 Cr bank debt talks & 3-mo spectrum extension"],
                 ["GoI converted ₹36,950 Cr dues to 48.99% equity (May 2025)", "₹18,000 Cr FPO (Apr 2024); severe AGR & subscriber pressure"]),
    StockProfile("YESBANK", "YESBANK.NS", "YES Bank", "Private Banking", "WEALTH_DESTROYER", 21.5, 67500.0, 6.0, 22.7, 65.0, 0.45, 0.45, 0.60, 0.25, False,
                 ["Q2 FY27 PAT ₹1,080 Cr (+65% YoY), NII ₹2,822 Cr (+22.7% YoY), GNPA 1.2% (-40 bps YoY), NNPA 0.2%, PCR 80.5%, CET-I 13.7%", "Advances >₹3L Cr (₹3,09,510 Cr, +23.7% YoY) & deposits >₹3.5L Cr (₹3,54,004 Cr) with ₹18,575 Cr FCNR(B) inflows"],
                 [">90% drop from 2018-20 crisis & SBI 2020 rescue", "SMBC 20% strategic stake deal (2025) & ₹48,000 Cr ARC cleanup (2022)"]),
    StockProfile("ZEEL", "ZEEL.NS", "Zee Entertainment Enterprises", "Media & Broadcasting", "WEALTH_DESTROYER", 69.0, 6630.0, 7.0, -2.0, -15.0, -0.30, 0.55, 0.45, 0.35, True,
                 ["FY26 rev ₹8,098.9 Cr (-2% YoY), adj. EBITDA ₹754.7 Cr (9.3% margin ex-₹408.4 Cr movie amortisation/impairment), cash ₹2,759.5 Cr", "ZEE5 rev +53% YoY to ₹1,488.8 Cr & EBITDA breakeven, but weak linear TV ad spend keeps stock near ~₹69 10Y low"],
                 ["Jan 2024 Sony $10Bn merger termination (-33% crash)", "2019 promoter pledge crisis & governance overhang"]),
    StockProfile("BANDHANBNK", "BANDHANBNK.NS", "Bandhan Bank", "Private Banking", "WEALTH_DESTROYER", 165.0, 26600.0, 11.0, 14.4, 455.8, 0.50, 0.45, 0.65, 0.30, False,
                 ["Q2 FY27 PAT ₹621.75 Cr (+455.8% YoY, +24% QoQ), NII ₹2,960 Cr (+14.4% YoY), provisions -37.7% YoY to ₹717.5 Cr, GNPA 3.11% vs 5.02% YoY", "EEB collection efficiency 99.3%, secured book 57%, advances ₹1.58L Cr; FII count dipped 347->333 & stock ~29% off 52W high"],
                 ["2024-25 microfinance over-borrowing & credit cost shock", "New MD & CEO transition (Jul 2024)"]),
    StockProfile("SPANDANA", "SPANDANA.BO", "Spandana Sphoorty Financial", "Microfinance", "WEALTH_DESTROYER", 245.0, 1750.0, -6.0, -18.4, -120.0, -0.55, -0.25, 0.45, 0.40, True,
                 ["Q2 FY27 total income ₹542.8 Cr (-18.4% YoY), net loss -₹68.4 Cr, GNPA 4.86%", "Tighter rural MFI guardrails & elevated credit costs keep multiples compressed"],
                 ["FY25 net loss -₹1,035 Cr & GNPA 5.63% on MFI stress"]),
    StockProfile("PVRINOX", "PVRINOX.NS", "PVR Inox", "Media & Multiplexes", "WEALTH_DESTROYER", 1280.0, 12550.0, 11.0, 16.6, 149.0, 0.65, 0.75, 0.75, 0.20, False,
                 ["Q2 FY27 total income ₹2,139 Cr (+16.6% YoY, +29.8% QoQ), EBITDA ₹475.2 Cr (22.3% margin, +44% YoY), PAT ₹263 Cr (+149% YoY), EPS ₹26.82", "Strongest Q2 on record (>₹4,000 Cr box office), turned net cash +₹141 Cr (₹604 Cr H1 FCF, ₹259 Cr debt repaid) & 30% surplus cash dividend policy"],
                 ["COVID multiplex shutdowns & OTT competition", "PVR-Inox merger (2023) & screen rationalization"]),
    StockProfile("ABFRL", "ABFRL.NS", "Aditya Birla Fashion & Retail", "Consumer Retail", "LAGGARD_10Y_LOW", 38.37, 4683.0, -4.0, 2.0, -35.0, -0.45, 0.25, 0.65, 0.20, True,
                 ["FY26 standalone net loss -₹351.49 Cr; Q2 FY27 rev ₹2,030 Cr (+2% YoY), EBITDA ₹67 Cr (-43% YoY), gross cash ₹1,143 Cr", "Down -50.07% YTD in 2026 (₹76.10 -> ₹38.00, near ₹35.80 10Y low) on festive shift & new-format launch costs"],
                 ["Demerged Madura / ABLBL (May 2025) & ₹4,239 Cr raise", "TCNS acquisition & persistent retail losses"]),
    StockProfile("WHIRLPOOL", "WHIRLPOOL.NS", "Whirlpool of India", "Consumer Electronics", "LAGGARD_10Y_LOW", 808.4, 10256.0, 12.0, 13.8, -40.0, -0.50, 0.70, 0.75, 0.20, True,
                 ["Q2 FY27 total income ₹1,930.96 Cr (+13.8% YoY, -30.9% QoQ), PBT ₹34.30 Cr (-40.3% YoY), PAT ₹25.08 Cr (-40% YoY, -75.6% QoQ), EPS ₹1.98", "Post-summer volume drop & +15% expense growth cut net margin to 1.3%; ~12.7% above ₹706 10Y low"],
                 ["Parent Whirlpool stake sale overhang (24% in Feb 2024; plans to ~20%)", "Market share & margin pressure"]),
    StockProfile("IEX", "IEX.NS", "Indian Energy Exchange", "Power Exchange", "LAGGARD_10Y_LOW", 111.0, 9871.0, 32.0, 10.7, 12.9, 0.20, 0.90, 0.80, 0.85, True,
                 ["Q2 FY27 rev ₹203.0 Cr (+10.7% YoY), PAT ₹139.2 Cr (+12.9% YoY); H1 PAT ₹274.0 Cr (+12.3% YoY)", "Down ~18% YTD in 2026 (~₹110) on CERC/Grid-India DAM market coupling overhang; 30 Nov 2026 Board approved exploring Mineral Exchange subsidiary"],
                 ["-15.37% 5Y CAGR; CERC coupling orders (Jun 2023 & Jul 2025)"]),
    StockProfile("IRCTC", "IRCTC.NS", "IRCTC", "Railways & Tourism", "LAGGARD_10Y_LOW", 445.0, 35612.0, 34.0, 16.33, -22.94, -0.25, 0.85, 0.55, 0.65, True,
                 ["Q2 FY27 rev ₹1,333.07 Cr (+16.33% YoY), EBITDA ₹407.96 Cr (+0.92% YoY, 30.6% margin), exceptional loss -₹116.30 Cr, PAT ₹263.56 Cr (-22.94% YoY)", "One-time Rail Neer GST anti-profiteering provision & SEBI Reg. 17(1)(b) independent director non-compliance since Apr 2026"],
                 ["-11.57% 5Y CAGR; Oct 2021 convenience-fee shock", "Navratna CPSE status (Mar 2025)"]),
    StockProfile("TATAELXSI", "TATAELXSI.NS", "Tata Elxsi", "IT Services", "LAGGARD_10Y_LOW", 3810.0, 23739.0, 24.0, 4.2, -4.0, -0.15, 0.90, 0.85, 0.20, True,
                 ["FY26 operating rev ₹3,757.4 Cr, PBT margin 23.4%; Q2 FY27 operating rev ₹993.8 Cr (+4.2% QoQ)", "Global auto R&D headwinds (-8.37% 5Y CAGR), but Q2 returned to +4.2% QoQ growth on GenAI & SDV wins"],
                 ["Multiple compression from >75x P/E on auto ER&D slowdown"]),
    StockProfile("INFY", "INFY.NS", "Infosys", "IT Services", "LAGGARD_10Y_LOW", 1171.0, 475381.0, 31.0, 10.7, 6.2, 0.05, 0.90, 0.88, 0.20, True,
                 ["Q2 FY27 rev ₹49,244 Cr (+10.7% YoY, $5,145M), OPM 21.0%, PAT ₹7,823 Cr (+6.2% YoY)", "₹26/sh interim dividend (23 Oct 2026); -7.31% 5Y CAGR on muted US discretionary tech spend"],
                 ["2017 leadership transition; 2024-25 US tech spend & tariff caution"]),
    StockProfile("TCS", "TCS.NS", "Tata Consultancy Services", "IT Services", "LAGGARD_10Y_LOW", 2546.0, 921165.0, 48.0, 11.2, 7.6, 0.10, 0.90, 0.90, 0.20, True,
                 ["Q2 FY27 rev ₹73,188 Cr (+11.2% YoY, $7,642M), OPM 24.0%, PAT ₹13,884 Cr (+7.6% YoY), TCV $9.6B", "Crossed $3.1B annualized AI revenue & ₹12/sh interim dividend (Oct 2026); -6.61% 5Y CAGR"],
                 ["Crossed $30B FY25 revenue & ~2% workforce restructuring (Jul 2025)"]),
    StockProfile("WAAREEINDO", "WAAREEINDO.BO", "Indosolar", "Electrical Equipment", "LAGGARD_10Y_LOW", 193.0, 804.0, 15.0, -23.19, -89.17, -0.75, 0.40, 0.65, 0.25, False,
                 ["Q2 FY27 standalone rev ₹155.59 Cr (-23.19% YoY vs ₹202.55 Cr), EBITDA ₹14.82 Cr (-79.05% YoY), PAT ₹5.02 Cr (-89.17% YoY)", "H1 FY27 rev down -43.62% YoY amid post-insolvency relisting & solar cell capacity ramp-up"],
                 ["Relisted Jun 2025 post-Waaree Energies insolvency takeover"]),
]


# ---------------------------------------------------------------------------
# 3. LOAD USER-ADDED STOCKS & TAGGED BASELINES (FROM APP'S selected_stocks.json)
# ---------------------------------------------------------------------------
def load_user_selected_data(cli_tagged: str, out_dir: str) -> Tuple[List[str], Dict[str, float]]:
    """
    Loads up to 5 stocks added by the user from `selected_stocks.json` along with optional
    `baselines` map (`{"CUPID": 445.70}`) to compute value/percentage change since tagged.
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
    return combined, baselines


def build_dynamic_stock_profile(symbol: str) -> StockProfile:
    clean_name = symbol
    sector = "Indian Equity"
    try:
        import yfinance as yf
        for suffix in (".NS", ".BO"):
            info = getattr(yf.Ticker(f"{symbol}{suffix}"), "info", None) or {}
            if info.get("shortName") or info.get("longName"):
                clean_name = info.get("shortName") or info.get("longName") or symbol
                sector = info.get("sector") or "Indian Equity"
                break
    except Exception:
        pass

    return StockProfile(
        symbol=symbol,
        yf_ticker=f"{symbol}.NS",
        name=clean_name,
        sector=sector,
        cohort="CUSTOM_DEMAT",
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
        key_2026_events=["Custom demat ticker monitored via multi-source news & technical radar"],
        key_historical_events=[],
    )


# ---------------------------------------------------------------------------
# 4. LIVE MARKET DATA, EARLY DISTRIBUTION & BREAKOUT DETECTOR
# ---------------------------------------------------------------------------
def fetch_live_market_snapshot(stock: StockProfile) -> Tuple[Dict, str]:
    fallback_ret_1m = max(-0.22, min(0.28, (stock.pat_growth_pct / 400.0) * (0.6 + 0.4 * stock.margin_signal)))
    data = {
        "ltp": stock.ref_price,
        "day_change_pct": 0.0,
        "ret_1m_pct": round(fallback_ret_1m * 100.0, 2),
        "vol_ratio": 1.0,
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
# 5. MULTI-SOURCE NEWS & CORPORATE CATALYST SCANNER (FALLS + RAPID RISES)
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


def fetch_market_wide_breakout_feed(now_ist: dt.datetime) -> List[Tuple[str, Optional[float], str]]:
    """
    Pulls broad Indian equity market RSS feeds (Google News India market catalysts + Economic Times Markets)
    so rapid-rise news affecting any tracked stock is caught even before ticker-specific queries index it.
    """
    feeds = [
        ("Google News Market Catalysts", "https://news.google.com/rss/search?q=NSE+OR+BSE+stock+(%22order+win%22+OR+%22bags+order%22+OR+%22guidance%22+OR+%22profit+jumps%22+OR+%22upper+circuit%22+OR+%22sebi%22)&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Economic Times Markets", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ]
    collected: List[Tuple[str, Optional[float], str]] = []
    for source_name, url in feeds:
        try:
            resp = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.text:
                root = ET.fromstring(resp.text)
                for item in root.findall(".//item")[:25]:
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
    """
    Blends 4 sources (yfinance news, Google News stock query, Google News catalyst query, and ET Markets RSS)
    to detect both pre-fall warnings AND rapid-rise breakout catalysts.
    """
    now_ist = dt.datetime.now(IST)
    raw_items: List[Tuple[str, Optional[float], str]] = []

    # Source 1: yfinance ticker news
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

    # Source 2: Google News India (company / ticker general)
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

    # Source 3: Google News India (targeted order wins / earnings / SEBI / upgrade reports)
    try:
        target_name = stock.name if (stock.name and stock.name != stock.symbol) else stock.symbol
        q2 = urllib.parse.quote(f'"{target_name}" (order OR profit OR results OR guidance OR SEBI OR target)')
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

    # Source 4: Match against market-wide ET & Google News catalyst headlines
    sym_lower = stock.symbol.lower()
    name_tokens = [w.lower() for w in stock.name.split() if len(w) >= 4 and w.lower() not in ("india", "limited", "industries", "technologies", "enterprises", "solutions")]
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
        headlines_out.append(f"[{src}] {norm}")

        for pattern, weight, label in NEGATIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                score = round(weight * recency_mult, 3)
                neg_scores.append(score)
                neg_triggers.append(f"{label} ({src}): \"{norm}\"")
                break

        for pattern, weight, label in POSITIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                score = round(weight * recency_mult, 3)
                pos_scores.append(score)
                pos_triggers.append(f"{label} ({src}): \"{norm}\"")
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
        "negative_triggers": neg_triggers[:4],
        "positive_triggers": pos_triggers[:4],
        "recent_headlines": headlines_out[:6],
        "sources_checked": sorted(sources_hit) if sources_hit else ["Yahoo Finance", "Google News India", "ET Markets"],
    }


# ---------------------------------------------------------------------------
# 6. BLENDED FORECASTING, RAPID-RISE RADAR & PRE-FALL ENGINE
# ---------------------------------------------------------------------------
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
    combined = max(-1.0, min(1.0, 0.38 * analog_score + 0.47 * micro_score + 0.38 * news_shock - drag_penalty))
    return combined, matched_analogs[:4]


def predict_horizons(
    stock: StockProfile,
    market: Dict,
    news_info: Dict,
    is_tagged: bool,
    is_custom: bool = False,
    tagged_baseline_price: Optional[float] = None,
) -> Dict:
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
        # Immediate forward catalyst boost or drop from multi-source news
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

    # --- Pre-Fall Early Warning Score (0–100) ---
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

    # --- Rapid-Rise News & Breakout Radar Score (0–100) ---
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
        surge_reasons.append(f"Blended 1W upside +{horizon_forecasts['1W']['expected_return_pct']:.2f}% (Target ₹{horizon_forecasts['1W']['target_price']:.2f})")
    if stock.pat_growth_pct >= 50.0:
        surge_reasons.append(f"Strong earnings momentum (PAT +{stock.pat_growth_pct:.1f}% YoY)")

    rapid_rise_alert = (
        surge_radar_score >= 50.0
        or (pos_news_strength >= 0.60 and horizon_forecasts["1W"]["expected_return_pct"] >= 2.0)
    )

    # --- Since-Tagged Value Added / Lost (if baseline exists in selected_stocks.json) ---
    since_tagged_change_inr = None
    since_tagged_change_pct = None
    if tagged_baseline_price and tagged_baseline_price > 0:
        since_tagged_change_inr = round(ltp - tagged_baseline_price, 2)
        since_tagged_change_pct = round(((ltp - tagged_baseline_price) / tagged_baseline_price) * 100.0, 2)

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
        "event_score": round(event_score, 3),
        "profit_score": profit_score,
        "pre_fall_risk_score": pre_fall_risk_score,
        "fall_warning_level": fall_warning_level,
        "surge_radar_score": surge_radar_score,
        "surge_level": surge_level,
        "rapid_rise_alert": rapid_rise_alert,
        "surge_reasons": surge_reasons[:4],
        "forecasts": horizon_forecasts,
        "matched_analogs": analogs,
        "key_2026_events": stock.key_2026_events,
        "key_historical_events": stock.key_historical_events,
        "recent_headlines": news_info.get("recent_headlines", []),
        "news_sources_checked": news_info.get("sources_checked", []),
        "major_fall_alert": major_fall_alert,
        "fall_reasons": fall_reasons,
    }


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

    selected_symbols, baselines = load_user_selected_data(tagged_cli, out_dir)
    tagged_set = set(selected_symbols)
    compendium_symbols = {s.symbol.upper() for s in COMPENDIUM_STOCKS}

    market_feed_items = fetch_market_wide_breakout_feed(now_ist)

    # 1. Score ALL compendium stocks so Top 20 most profitable stocks always stay at 20 items
    compendium_results: List[Dict] = []
    for stock in COMPENDIUM_STOCKS:
        sym_up = stock.symbol.upper()
        is_tagged = sym_up in tagged_set
        mkt, resolved_yf = fetch_live_market_snapshot(stock)
        news_info = fetch_multi_source_news(stock, resolved_yf, market_feed_items)
        rec = predict_horizons(
            stock,
            mkt,
            news_info,
            is_tagged=is_tagged,
            is_custom=False,
            tagged_baseline_price=baselines.get(sym_up),
        )
        compendium_results.append(rec)

    top_20_overall = sorted(compendium_results, key=lambda x: x["profit_score"], reverse=True)[:20]
    top_20_by_horizon = {
        h: sorted(compendium_results, key=lambda x: x["forecasts"][h]["expected_return_pct"], reverse=True)[:20]
        for h in HORIZONS
    }

    # 2. Score any additional custom demat stocks added by the user from the app
    custom_results: List[Dict] = []
    for sym in selected_symbols:
        if sym not in compendium_symbols:
            dyn_profile = build_dynamic_stock_profile(sym)
            mkt, resolved_yf = fetch_live_market_snapshot(dyn_profile)
            news_info = fetch_multi_source_news(dyn_profile, resolved_yf, market_feed_items)
            rec = predict_horizons(
                dyn_profile,
                mkt,
                news_info,
                is_tagged=True,
                is_custom=True,
                tagged_baseline_price=baselines.get(sym),
            )
            custom_results.append(rec)

    all_results = compendium_results + custom_results

    # 3. Build Multi-Source News Rapid-Rise Radar list (top 15 rising catalysts across all stocks)
    news_surge_radar = sorted(
        [r for r in all_results if r["surge_radar_score"] >= 34.0 or r["rapid_rise_alert"]],
        key=lambda x: x["surge_radar_score"],
        reverse=True,
    )[:15]
    if not news_surge_radar:
        news_surge_radar = sorted(all_results, key=lambda x: x["surge_radar_score"], reverse=True)[:10]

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

    payload = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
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
    parser = argparse.ArgumentParser(description="Top-20 profitable + News Surge Radar + Pre-Fall predictor")
    parser.add_argument("--tagged", type=str, default="PTCIL,CUPID,WAAREERTL,IDEA,IEX,YESBANK", help="Comma-separated default tagged tickers")
    parser.add_argument("--out-dir", type=str, default="output", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    payload = run_cycle(args.tagged, args.out_dir)

    print(
        f"Run complete at {payload['generated_at_ist']} | Top 20: {len(payload['top_20_profitable'])} | "
        f"News Surge Radar: {len(payload['news_surge_radar'])} | Pre-Fall Alerts: {len(payload['immediate_fall_alerts'])}"
    )


if __name__ == "__main__":
    main()
