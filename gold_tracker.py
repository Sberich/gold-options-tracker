"""
CME Multi-Asset Options & Vol2Vol Tracker v2.1 (Hardened)
─────────────────────────────────────────────────────────
รองรับ: Gold, Silver, Oil, S&P 500, Nasdaq, Bitcoin

Changelog v2.1 (2026-12-29):
  - [FIX] Front-Month: เลือก expiry ที่ Total OI สูงสุดในช่วง 12–65 DTE
  - [FIX] Front-Week/0DTE: รองรับ 0 DTE active และ fallback วันหยุด 8–14 DTE
  - [FIX] Expected Ranges: ใช้ 252 วันทำการสำหรับ TradFi (365 สำหรับ BTC) + ป้าย ±1σ ~68%
  - [FIX] Spot Gold: ให้ Gold-API (XAU/USD จริง) เป็นหลัก, Binance PAXG เป็นสำรอง + ระบุป้ายตามจริง
  - [FIX] Pine Script: ปรับระดับเป็น XAUUSD Spot อัตโนมัติ (แนบ Futures ใน comment) + ใช้ na เมื่อ None
  - [FEAT] OI Flow: เพิ่ม P/C Ratio, Net ΔOI และ Fresh OI รายวัน (+C / +P) + จำนวนสัญญาที่ Wall
  - [FEAT] Trade Date: ดึงวันที่ OI As-of จาก CME TradeDatePicker มาแสดง
  - [HARDEN] ตรวจ header Row 2 (C/P), validate_cme_data, IV sanity bounds, session retry
  - [HARDEN] Timezone fallback UTC+7 (กัน crash บนเครื่องไม่มี tzdata)
  - [HARDEN] ASCII chart: clamp ขอบ 10 แถว, แสดง ▪ เมื่อ OI น้อยมาก, รองรับหลาย tag (เช่น NOW/MP)
  - [HARDEN] เรียงลำดับ embed ตาม ASSETS, ส่ง warning embed เมื่อบางตัวล้มเหลว, ตรวจ sent_count
Changelog v2.0 (2026-10-23):
  - [FIX] BTC IV: ใช้ Deribit DVOL แทน ^VIX ที่ผิดชนิด (38% vs 19%)
  - [FIX] Per-Expiry Parsing: แยก front-month (≈30 DTE) + front-week (1-5 DTE)
  - [FIX] Accurate DTE: แกะ DTE จาก inner font-size <span> ไม่สับสนกับเลขปี 2026
  - [FIX] Timezone: ใช้ Asia/Bangkok แทน UTC ช้ากว่า 7 ชม.
  - [FIX] Spot Gold: ใช้ data-api.binance.vision + sanity check (<2% deviation)
  - [HARDEN] ค้นหาตารางด้วย CSS class 'grid-thm' + Header content แทน tables[6]
  - [HARDEN] ตรวจ content verification ป้องกัน challenge/error page
  - [HARDEN] ลด max_workers=2 + jitter ป้องกัน Akamai WAF rate-limit
  - [HARDEN] Discord raise_for_status + 429 retry backoff
  - [HARDEN] IV fallback แสดง ⚠️ ไม่ซ่อนความล้มเหลว
  - [HARDEN] safe_process_asset isolate error ต่อ asset
  - [HARDEN] Robust Walls: fallback หา strike ที่มี max OI ป้องกัน N/A
  - [DATA] เก็บ Prior-Day OI ไว้ใน data structure (ΔOI-ready)
"""

import os
import re
import sys
import math
import time
import random
import logging
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ── Logging ────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tracker")

# ── Config ─────────────────────────────────────────────
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
try:
    TZ = ZoneInfo("Asia/Bangkok")
except Exception:
    TZ = timezone(timedelta(hours=7))

ASSETS = {
    "gold": {
        "name": "Gold (COMEX GC)",
        "icon": "🥇",
        "pid": 40,
        "color": 16766720,       # Gold
        "iv_source": "yahoo",
        "iv_symbol": "^GVZ",
        "iv_fallback": 0.231,
        "unit": "$",
        "decimals": 1,
        "cal_days": 365,
        "trading_days": 252,
    },
    "silver": {
        "name": "Silver (COMEX SI)",
        "icon": "🥈",
        "pid": 41,
        "color": 12632256,       # Silver
        "iv_source": "yahoo",
        "iv_symbol": "^VXSLV",
        "iv_fallback": 0.300,
        "unit": "$",
        "decimals": 3,
        "cal_days": 365,
        "trading_days": 252,
    },
    "oil": {
        "name": "Crude Oil WTI (NYMEX CL)",
        "icon": "🛢️",
        "pid": 30,
        "color": 3447003,        # Blue
        "iv_source": "yahoo",
        "iv_symbol": "^OVX",
        "iv_fallback": 0.350,
        "unit": "$",
        "decimals": 2,
        "cal_days": 365,
        "trading_days": 252,
    },
    "sp500": {
        "name": "E-mini S&P 500 (CME ES)",
        "icon": "📈",
        "pid": 103,
        "color": 3066993,        # Green
        "iv_source": "yahoo",
        "iv_symbol": "^VIX",
        "iv_fallback": 0.160,
        "unit": "pts",
        "decimals": 2,
        "cal_days": 365,
        "trading_days": 252,
    },
    "nasdaq": {
        "name": "E-mini Nasdaq 100 (CME NQ)",
        "icon": "💻",
        "pid": 121,
        "color": 10181046,       # Purple
        "iv_source": "yahoo",
        "iv_symbol": "^VXN",
        "iv_fallback": 0.200,
        "unit": "pts",
        "decimals": 2,
        "cal_days": 365,
        "trading_days": 252,
    },
    "btc": {
        "name": "Bitcoin Futures (CME BTC)",
        "icon": "₿",
        "pid": 360,
        "color": 16098851,       # Bitcoin Orange
        "iv_source": "deribit",  # ← v2.0: Deribit DVOL แทน ^VIX
        "iv_symbol": "BTC",
        "iv_fallback": 0.520,
        "unit": "$",
        "decimals": 0,
        "cal_days": 365,         # crypto trades 24/7 → calendar days
        "trading_days": 365,
    },
}

HEADERS_CME = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cmegroup.com/",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ══════════════════════════════════════════════════════
#  Utilities
# ══════════════════════════════════════════════════════

def make_session(retries=3, backoff=0.8):
    """Create requests.Session with automatic retry + backoff."""
    s = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def safe_int(text):
    """Convert text → int อย่างปลอดภัย (รองรับ '', '1,234', '1234.0')."""
    if not text:
        return 0
    text = text.strip().replace(",", "")
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        return 0


def fmt(val, d):
    """Format ตัวเลขตามจำนวนทศนิยมของ asset (เติม 0 ท้ายให้สม่ำเสมอ)."""
    if val is None:
        return "N/A"
    if d == 0:
        return str(int(round(val)))
    return f"{val:.{d}f}"


def fmt_pine(val, d):
    """Format ตัวเลขสำหรับ Pine Script (คืน 'na' เมื่อ None เพื่อกัน compile error)."""
    if val is None:
        return "na"
    return fmt(val, d)


# ══════════════════════════════════════════════════════
#  CME QuikStrike Parser (Hardened)
# ══════════════════════════════════════════════════════

def find_oi_table(soup):
    """ค้นหาตาราง OI heatmap จาก CSS class + content ไม่ใช่จาก index."""
    for table in soup.find_all("table"):
        classes = table.get("class", [])
        if "grid-thm" in classes:
            text = table.get_text()
            if "Strike" in text and "DTE" in text:
                return table
    return None


def parse_trade_date(soup):
    """ดึงวันที่ Trade Date (OI As-of) จาก CME TradeDatePicker."""
    for suffix in ("ucTradeDatePicker_lblTrigger", "ucTradeDatePicker_lnkTrigger"):
        el = soup.find(id=lambda x: x and suffix in x)
        if el:
            raw = el.get_text(" ", strip=True)
            if raw:
                return re.sub(r"^[A-Za-z]{3},\s*", "", raw).strip()
    return ""


def parse_expiry_headers(table):
    """
    แกะ header ของตาราง เพื่อดึงข้อมูล expiration แต่ละอันอย่างแม่นยำ
    สกัด DTE จาก inner span เพื่อไม่ให้เลขปี (เช่น GCZ6) ปนกับเลข DTE (เช่น 1 DTE)
    Returns: list of dict {code, dte, expires_date, underlying_price}
    """
    rows = table.find_all("tr")
    if len(rows) < 3:
        return []

    r0_cells = rows[0].find_all(["th", "td"])   # Underlying futures
    r1_cells = rows[1].find_all(["th", "td"])   # Expiry codes + DTE
    r2_cells = rows[2].find_all(["th", "td"])   # Sub-headers: C / P

    # ตรวจโครงสร้าง Row 2 กัน CME เปลี่ยน layout หรือแทรกคอลัมน์ Total
    sub_labels = [c.get_text(strip=True).upper() for c in r2_cells]
    c_count = sum(1 for lbl in sub_labels if lbl == "C")
    p_count = sum(1 for lbl in sub_labels if lbl == "P")
    if c_count < 1 or p_count < 1:
        log.error(
            f"Unexpected Row 2 header structure (C={c_count}, P={p_count}): {sub_labels[:10]}"
        )
        return []

    expirations = []
    for i in range(1, len(r1_cells)):            # ข้าม cell แรก "Strike"
        th = r1_cells[i]
        span = th.find("span")

        dte = 999
        code = ""
        expires_date = ""

        if span:
            # ดึงวันหมดอายุจาก title attribute
            title = span.get("title", "")
            date_match = re.search(r"Expires?:\s*(.+)", title)
            if date_match:
                expires_date = date_match.group(1).strip()

            # สกัด DTE จาก inner span font-size:90% โดยตรง
            inner_dte = span.find("span", style=lambda s: s and "font-size" in s)
            if inner_dte:
                try:
                    dte = int(inner_dte.get_text(strip=True))
                except ValueError:
                    pass

            # สกัด code โดยการตัด DTE และตัวเลข DTE ท้ายข้อความ
            full_span_text = span.get_text(strip=True)
            clean = re.sub(r"DTE$", "", full_span_text, flags=re.IGNORECASE).strip()
            if dte != 999 and clean.endswith(str(dte)):
                code = clean[:-len(str(dte))].strip()
            else:
                m = re.match(r"^(.*?)(?:\s*\d+)?$", clean)
                code = m.group(1).strip() if m else clean
        else:
            code = th.get_text(strip=True)

        # ดึงราคา underlying futures จาก Row 0
        underlying_price = 0.0
        if i < len(r0_cells):
            for sp in r0_cells[i].find_all("span"):
                inner = sp.find("span")
                if inner and inner.text.strip():
                    try:
                        underlying_price = float(
                            inner.text.strip().replace(",", "")
                        )
                        break
                    except ValueError:
                        pass

        expirations.append({
            "code": code,
            "dte": dte,
            "expires_date": expires_date,
            "underlying_price": underlying_price,
        })

    return expirations


def parse_oi_data(table, num_expirations):
    """
    แกะข้อมูล OI ต่อ strike ต่อ expiry (พร้อม prior-day OI จาก title)
    Returns: {strike: [{call_oi, put_oi, prior_call, prior_put}, ...]}
    """
    rows = table.find_all("tr")
    data = {}

    for row in rows:
        cells = row.find_all(["td", "th"])
        if not cells:
            continue

        # ตรวจว่า cell แรกเป็น strike price หรือไม่
        strike_text = cells[0].get_text(strip=True).replace(",", "")
        try:
            strike = float(strike_text)
            if strike <= 0:
                continue
        except ValueError:
            continue

        # Cell ที่เหลือคือคู่ (Call OI, Put OI) ต่อ expiry
        data_cells = cells[1:]
        expiry_data = []

        for exp_idx in range(num_expirations):
            c_idx = exp_idx * 2
            p_idx = exp_idx * 2 + 1

            call_oi = 0
            put_oi = 0
            prior_call = 0
            prior_put = 0

            if c_idx < len(data_cells):
                c_text = data_cells[c_idx].get_text(strip=True).replace(",", "")
                call_oi = safe_int(c_text)
                prior_call = safe_int(
                    data_cells[c_idx].get("title", "").replace(",", "")
                )

            if p_idx < len(data_cells):
                p_text = data_cells[p_idx].get_text(strip=True).replace(",", "")
                put_oi = safe_int(p_text)
                prior_put = safe_int(
                    data_cells[p_idx].get("title", "").replace(",", "")
                )

            expiry_data.append({
                "call_oi": call_oi,
                "put_oi": put_oi,
                "prior_call": prior_call,
                "prior_put": prior_put,
            })

        data[strike] = expiry_data

    return data


def _calc_expiry_total_oi(oi_data, num_expirations):
    """คำนวณ Total OI (Call + Put) ต่อ index ของ expiry."""
    totals = {}
    if not oi_data:
        return totals
    for idx in range(num_expirations):
        tot = 0
        for elist in oi_data.values():
            if idx < len(elist):
                tot += elist[idx]["call_oi"] + elist[idx]["put_oi"]
        totals[idx] = tot
    return totals


def select_front_month(expirations, oi_data=None):
    """
    เลือก Front-Month expiry ในช่วง 12–65 DTE โดยเน้น Total OI สูงสุด
    (กัน oil/sp500/nasdaq ไปหยิบ weekly เล็กๆ แทน monthly OPEX หลัก)
    """
    exp_ois = _calc_expiry_total_oi(oi_data, len(expirations))

    candidates = []
    for idx, e in enumerate(expirations):
        if 12 <= e["dte"] <= 65:
            oi = exp_ois.get(idx, 0) if oi_data else 0
            candidates.append((idx, e, oi))

    if oi_data:
        active = [c for c in candidates if c[2] > 0]
        if active:
            best = max(active, key=lambda c: (c[2], -abs(c[1]["dte"] - 30)))
            return best[1]

    if candidates:
        best = min(candidates, key=lambda c: abs(c[1]["dte"] - 30))
        return best[1]

    if expirations:
        if oi_data:
            active_all = [
                (idx, e, exp_ois.get(idx, 0))
                for idx, e in enumerate(expirations)
                if exp_ois.get(idx, 0) > 0
            ]
            if active_all:
                return min(active_all, key=lambda c: (abs(c[1]["dte"] - 30), -c[2]))[1]
        return min(expirations, key=lambda e: abs(e["dte"] - 30))
    return None


def select_front_week(expirations, oi_data=None):
    """
    เลือก Front-Week / 0DTE expiry ที่ยังมี OI จริง
    เน้น 0–7 DTE (ใกล้หมดอายุที่สุด) และ fallback ไป 8–14 DTE ช่วงวันหยุดยาว
    """
    exp_ois = _calc_expiry_total_oi(oi_data, len(expirations))

    def _is_active(idx):
        return (exp_ois.get(idx, 0) > 0) if oi_data else True

    near = [(idx, e) for idx, e in enumerate(expirations) if 0 <= e["dte"] <= 7 and _is_active(idx)]
    if near:
        return min(near, key=lambda c: c[1]["dte"])[1]

    holiday_fb = [(idx, e) for idx, e in enumerate(expirations) if 8 <= e["dte"] <= 14 and _is_active(idx)]
    if holiday_fb:
        return min(holiday_fb, key=lambda c: c[1]["dte"])[1]

    return None


def extract_expiry_oi(oi_data, exp_index):
    """ดึง Call/Put OI dict สำหรับ expiry ที่ระบุ."""
    calls = {}
    puts = {}
    for strike, expiry_list in oi_data.items():
        if exp_index < len(expiry_list):
            d = expiry_list[exp_index]
            calls[strike] = d["call_oi"]
            puts[strike] = d["put_oi"]
    return calls, puts


def extract_expiry_delta_oi(oi_data, exp_index):
    """
    ดึง ΔOI (วันนี้ - วันก่อน) สำหรับ expiry ที่ระบุ
    คืน (None, None) ถ้าทั้ง expiry ไม่มีข้อมูล Prior OI (กันรายงาน +100% หลอก)
    """
    has_prior = False
    d_calls = {}
    d_puts = {}
    for strike, expiry_list in oi_data.items():
        if exp_index < len(expiry_list):
            d = expiry_list[exp_index]
            if d["prior_call"] > 0 or d["prior_put"] > 0:
                has_prior = True
            d_calls[strike] = d["call_oi"] - d["prior_call"]
            d_puts[strike] = d["put_oi"] - d["prior_put"]
    if not has_prior:
        return None, None
    return d_calls, d_puts


def validate_cme_data(price, calls, puts):
    """ตรวจความสมบูรณ์ของข้อมูล CME ก่อนคำนวณ."""
    if price is None or price <= 0:
        return False, f"Invalid underlying price: {price}"
    strikes = sorted(set(calls.keys()) | set(puts.keys()))
    if len(strikes) < 5:
        return False, f"Too few strikes ({len(strikes)} < 5)"
    total_oi = sum(calls.values()) + sum(puts.values())
    if total_oi <= 0:
        return False, "Total OI is zero"
    if not (strikes[0] * 0.80 <= price <= strikes[-1] * 1.20):
        return False, f"Price {price} far outside strike range [{strikes[0]}..{strikes[-1]}]"
    return True, "ok"


def fetch_cme_data(pid):
    """
    ดึงและแกะข้อมูล CME QuikStrike VOI Heatmap
    Returns: (expirations, oi_data, price, trade_date) หรือ None เมื่อล้มเหลว
    """
    url = (
        f"https://cmegroup-tools.quikstrike.net/User/QuikStrikeView.aspx"
        f"?pid={pid}&viewitemid=IntegratedVOIHeatMap"
    )

    session = make_session(retries=3, backoff=1.0)
    session.headers.update(HEADERS_CME)

    try:
        resp = session.get(url, timeout=25)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error(f"CME request failed (pid={pid}): {e}")
        return None

    # ── ตรวจ challenge/error page ──
    if "QuikStrike Error" in resp.text or "Access Denied" in resp.text:
        log.error(f"CME returned error/challenge page (pid={pid}), len={len(resp.text)}")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    trade_date = parse_trade_date(soup)

    # ── ค้นหาตารางด้วย class ไม่ใช่ index ──
    table = find_oi_table(soup)
    if not table:
        log.error(f"OI heatmap table not found (pid={pid}), total tables={len(soup.find_all('table'))}")
        return None

    expirations = parse_expiry_headers(table)
    if not expirations:
        log.error(f"No expirations parsed (pid={pid})")
        return None

    oi_data = parse_oi_data(table, len(expirations))
    if not oi_data:
        log.error(f"No OI data parsed (pid={pid})")
        return None

    # ใช้ราคา underlying ของ front-month เป็นราคาอ้างอิง
    front = select_front_month(expirations, oi_data)
    price = front["underlying_price"] if front else 0.0

    # Fallback: ราคาจาก expiry แรก
    if price == 0.0 and expirations:
        price = expirations[0]["underlying_price"]

    log.info(
        f"CME pid={pid}: price={price}, expirations={len(expirations)}, "
        f"strikes={len(oi_data)}, as_of='{trade_date}'"
    )
    return expirations, oi_data, price, trade_date


# ══════════════════════════════════════════════════════
#  IV Sources
# ══════════════════════════════════════════════════════

def get_iv_yahoo(symbol, fallback):
    """ดึง IV จาก Yahoo Finance (GVZ, VXSLV, OVX, VIX, VXN)."""
    try:
        session = make_session(retries=2, backoff=0.5)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        resp = session.get(
            url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6
        )
        resp.raise_for_status()
        p = resp.json()["chart"]["result"][0]["meta"]["regularMarketPrice"]
        iv = float(p) / 100
        if not (0.01 <= iv <= 5.0):
            log.warning(f"Yahoo IV out of bounds ({symbol}): {iv} → fallback {fallback}")
            return fallback, True
        log.info(f"Yahoo IV ({symbol}): {iv:.3f}")
        return iv, False   # (value, is_fallback)
    except Exception as e:
        log.warning(f"Yahoo IV failed ({symbol}): {e} → fallback {fallback}")
        return fallback, True


def get_iv_deribit(currency="BTC", fallback=0.52):
    """ดึง 30-day IV จาก Deribit DVOL (สำหรับ crypto)."""
    try:
        session = make_session(retries=2, backoff=0.5)
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 86400 * 1000   # 24 ชม. ก่อน
        url = (
            f"https://www.deribit.com/api/v2/public/get_volatility_index_data"
            f"?currency={currency}"
            f"&start_timestamp={start_ms}"
            f"&end_timestamp={now_ms}"
            f"&resolution=1D"
        )
        resp = session.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()["result"]["data"]
        if data:
            dvol = float(data[-1][4])   # close value
            iv = dvol / 100             # DVOL มาเป็น % (เช่น 37.8 → 0.378)
            if not (0.05 <= iv <= 5.0):
                log.warning(f"Deribit DVOL out of bounds ({currency}): {iv} → fallback {fallback}")
                return fallback, True
            log.info(f"Deribit DVOL ({currency}): {iv:.3f}")
            return iv, False
    except Exception as e:
        log.warning(f"Deribit DVOL failed ({currency}): {e} → fallback {fallback}")
    return fallback, True


def get_volatility(cfg):
    """เลือก IV source ตาม asset config."""
    source = cfg.get("iv_source", "yahoo")
    if source == "deribit":
        return get_iv_deribit(cfg["iv_symbol"], cfg["iv_fallback"])
    return get_iv_yahoo(cfg["iv_symbol"], cfg["iv_fallback"])


# ══════════════════════════════════════════════════════
#  Spot Gold
# ══════════════════════════════════════════════════════

def get_spot_gold():
    """
    ดึงราคาทอง Spot (XAU/USD): ใช้ Gold-API.com เป็นหลัก (Spot จริง)
    และ fallback ไป Binance Vision (PAXG proxy) เมื่อหลักล้มเหลว
    Returns: (price, source_name, is_proxy)
    """
    sources = [
        (
            "Gold-API",
            "https://api.gold-api.com/price/XAU",
            lambda d: float(d["price"]),
            False,
        ),
        (
            "Binance Vision",
            "https://data-api.binance.vision/api/v3/ticker/price?symbol=PAXGUSDT",
            lambda d: float(d["price"]),
            True,
        ),
    ]

    session = make_session(retries=2, backoff=0.5)
    for name, url, parser, is_proxy in sources:
        try:
            r = session.get(url, timeout=6)
            r.raise_for_status()
            price = round(parser(r.json()), 1)
            if price <= 0:
                log.warning(f"Spot gold {name} returned non-positive price: {price}")
                continue
            log.info(f"Spot gold from {name}: {price} (proxy={is_proxy})")
            return price, name, is_proxy
        except Exception as e:
            log.warning(f"Spot gold {name} failed: {e}")

    return None, None, False


# ══════════════════════════════════════════════════════
#  Calculations
# ══════════════════════════════════════════════════════

def calc_ranges(price, iv, trading_days, decimals):
    """
    คำนวณ Expected Range (±1σ ≈ 68% probability):
      - 1-Day / 5-Day: ใช้ trading_days (252 สำหรับ TradFi, 365 สำหรับ BTC)
      - 30-Day: ใช้ 30/365 (1 เดือนปฏิทิน)
    """
    d = decimals
    m_1d = price * iv * math.sqrt(1 / trading_days)
    m_5d = price * iv * math.sqrt(5 / trading_days)
    m_30d = price * iv * math.sqrt(30 / 365)
    return (
        (round(price - m_1d, d), round(price + m_1d, d), round(m_1d, d)),
        (round(price - m_5d, d), round(price + m_5d, d), round(m_5d, d)),
        (round(price - m_30d, d), round(price + m_30d, d), round(m_30d, d)),
    )


def calc_max_pain(calls, puts, price):
    """คำนวณ Max Pain (strike ที่ option writer เจ็บน้อยสุด)."""
    strikes = sorted(set(calls.keys()) | set(puts.keys()))
    strikes = [s for s in strikes if price * 0.85 <= s <= price * 1.15]
    if not strikes:
        strikes = sorted(set(calls.keys()) | set(puts.keys()))
    if not strikes:
        return None

    pain = {}
    for test in strikes:
        loss = 0.0
        for s, oi in calls.items():
            if s < test:
                loss += (test - s) * oi
        for s, oi in puts.items():
            if s > test:
                loss += (s - test) * oi
        pain[test] = loss

    return min(pain, key=pain.get)


def find_walls(calls, puts, price):
    """
    หา Call Wall (max Call OI เหนือราคา) & Put Wall (max Put OI ใต้ราคา)
    พร้อม fallback หา strike ที่มี max OI รวมกรณีราคากระโดดหลุดขอบตาราง 31 strikes
    """
    calls_above = {s: oi for s, oi in calls.items() if s >= price and oi > 0}
    call_wall = max(calls_above, key=calls_above.get) if calls_above else None
    if call_wall is None:
        calls_any = {s: oi for s, oi in calls.items() if oi > 0}
        call_wall = max(calls_any, key=calls_any.get) if calls_any else None

    puts_below = {s: oi for s, oi in puts.items() if s <= price and oi > 0}
    put_wall = max(puts_below, key=puts_below.get) if puts_below else None
    if put_wall is None:
        puts_any = {s: oi for s, oi in puts.items() if oi > 0}
        put_wall = max(puts_any, key=puts_any.get) if puts_any else None

    return call_wall, put_wall


# ══════════════════════════════════════════════════════
#  ASCII Chart
# ══════════════════════════════════════════════════════

def _oi_bar(oi, max_oi):
    """แปลง OI เป็นแท่ง ASCII (ไม่ให้ค่าบวกน้อยๆ หายเป็นช่องว่าง)."""
    if oi <= 0:
        return ""
    ratio = oi / max_oi
    if ratio < 0.125:
        return "▪"
    return "█" * max(1, min(4, round(ratio * 4)))


def _fmt_strike(s):
    """Format strike แบบกระชับโดยไม่ทำทศนิยม .25/.75 หาย (เช่น Silver)."""
    if s == int(s):
        return f"{int(s)}"
    return f"{s:.2f}".rstrip("0").rstrip(".")


def make_ascii_chart(calls, puts, price, max_pain, call_wall, put_wall, n=10):
    """สร้าง ASCII OI chart แบบกระชับ (ไม่ตกบรรทัดบนมือถือ, แสดง ▪ สำหรับ OI น้อย)."""
    strikes = sorted(set(calls.keys()) | set(puts.keys()))
    strikes = [s for s in strikes if calls.get(s, 0) > 0 or puts.get(s, 0) > 0]
    if not strikes:
        return ""

    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - price))
    start = max(0, min(atm_idx - n // 2, len(strikes) - n))
    subset = strikes[start : start + n][::-1]   # High → Low (TradingView style)

    max_oi = max(
        (max(calls.get(s, 0), puts.get(s, 0)) for s in subset), default=1
    ) or 1

    strike_labels = [_fmt_strike(s) for s in subset]
    w = max(6, max((len(lbl) for lbl in strike_labels), default=6))
    sep_len = w + 15

    closest_diff = min(abs(x - price) for x in subset)

    lines = ["```", f"{'STRIKE':>{w}} | {'CALL':^4} | {'PUT':^4}"]
    lines.append("-" * sep_len)

    for s, s_str in zip(subset, strike_labels):
        c_bar = _oi_bar(calls.get(s, 0), max_oi)
        p_bar = _oi_bar(puts.get(s, 0), max_oi)
        tags = []
        if abs(s - price) == closest_diff:
            tags.append("NOW")
        if max_pain is not None and s == max_pain:
            tags.append("MP")
        if call_wall is not None and s == call_wall:
            tags.append("CW")
        if put_wall is not None and s == put_wall:
            tags.append("PW")
        tag = f" ←{'/'.join(tags[:2])}" if tags else ""
        lines.append(f"{s_str:>{w}} | {c_bar:<4} | {p_bar:<4}{tag}")

    lines.append("```")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════
#  Main Asset Processor
# ══════════════════════════════════════════════════════

def process_asset(key):
    """ดึงข้อมูล CME → คำนวณ → สร้าง Discord embed สำหรับ 1 asset."""
    cfg = ASSETS.get(key)
    if not cfg:
        log.error(f"Unknown asset key: {key}")
        return None

    log.info(f"▶ Processing {cfg['name']} ...")

    # ─── 1. ดึงข้อมูล CME ───
    result = fetch_cme_data(cfg["pid"])
    if not result:
        log.error(f"CME data unavailable for {cfg['name']}")
        return None

    expirations, oi_data, price, trade_date = result
    d = cfg["decimals"]
    unit = cfg["unit"]

    # ─── 2. เลือก Front-Month Expiry ───
    front = select_front_month(expirations, oi_data)
    if not front:
        log.error(f"No front-month expiry for {cfg['name']}")
        return None

    front_idx = expirations.index(front)
    front_calls, front_puts = extract_expiry_oi(oi_data, front_idx)

    # ─── 2a. ตรวจความสมบูรณ์ของข้อมูล CME ───
    is_valid, reason = validate_cme_data(price, front_calls, front_puts)
    if not is_valid:
        log.error(f"CME data validation failed for {cfg['name']}: {reason}")
        raise ValueError(reason)

    # ─── 2b. Front-Week / 0DTE (ถ้ามี) ───
    front_week = select_front_week(expirations, oi_data)
    fw_info = ""
    if front_week and front_week != front:
        fw_idx = expirations.index(front_week)
        fw_calls, fw_puts = extract_expiry_oi(oi_data, fw_idx)
        fw_cw, fw_pw = find_walls(fw_calls, fw_puts, price)
        if fw_cw is not None or fw_pw is not None:
            fw_label = "0DTE (วันนี้)" if front_week["dte"] == 0 else f"Weekly ({front_week['dte']}D)"
            fw_info = (
                f"\n⚡ **{fw_label}:** "
                f"Call `{fmt(fw_cw, d)}` • Put `{fmt(fw_pw, d)}`"
            )

    # ─── 2c. P/C Ratio & ΔOI Flow (front-month) ───
    total_call = sum(front_calls.values())
    total_put = sum(front_puts.values())
    pcr_str = f"{total_put / total_call:.2f}" if total_call > 0 else "N/A"
    d_calls, d_puts = extract_expiry_delta_oi(oi_data, front_idx)
    if d_calls is not None and d_puts is not None:
        net_dc = sum(d_calls.values())
        net_dp = sum(d_puts.values())
        flow_info = f"\n📊 **OI Flow:** P/C `{pcr_str}` • ΔC `{net_dc:+d}` / ΔP `{net_dp:+d}`"
        top_dc = max(d_calls.items(), key=lambda x: x[1], default=(None, 0))
        top_dp = max(d_puts.items(), key=lambda x: x[1], default=(None, 0))
        fresh_parts = []
        if top_dc[0] is not None and top_dc[1] >= 10:
            fresh_parts.append(f"+C `{_fmt_strike(top_dc[0])}` ({top_dc[1]:+d})")
        if top_dp[0] is not None and top_dp[1] >= 10:
            fresh_parts.append(f"+P `{_fmt_strike(top_dp[0])}` ({top_dp[1]:+d})")
        if fresh_parts:
            flow_info += f"\n🔥 **Fresh OI:** {' • '.join(fresh_parts)}"
    else:
        flow_info = f"\n📊 **P/C Ratio:** `{pcr_str}`"

    # ─── 3. ดึง IV ───
    iv, iv_is_fallback = get_volatility(cfg)
    iv_pct = f"{iv * 100:.1f}%"
    if iv_is_fallback:
        iv_pct += " ⚠️(fallback)"

    # ─── 4. คำนวณ Expected Ranges (±1σ ~68%) ───
    r_1d, r_5d, r_30d = calc_ranges(price, iv, cfg.get("trading_days", cfg["cal_days"]), d)

    # ─── 5. Max Pain & Walls (front-month) ───
    max_pain = calc_max_pain(front_calls, front_puts, price)
    call_wall, put_wall = find_walls(front_calls, front_puts, price)
    cw_oi_str = f" ({front_calls.get(call_wall, 0):,})" if call_wall is not None else ""
    pw_oi_str = f" ({front_puts.get(put_wall, 0):,})" if put_wall is not None else ""

    # ─── 6. ASCII chart (front-month OI) ───
    chart = make_ascii_chart(
        front_calls, front_puts, price, max_pain, call_wall, put_wall
    )

    # ─── 7. Spot Gold + Spread (เฉพาะทองคำ) ───
    spot_note = ""
    valid_spot = None
    spread = None
    spread_sign = ""
    if key == "gold":
        spot, spot_source, is_proxy = get_spot_gold()
        if spot:
            spread_val = round(price - spot, d)
            # Sanity check: spread ไม่ควรเกิน 2% ของ futures
            if abs(spread_val) < price * 0.02:
                valid_spot = spot
                spread = spread_val
                spread_sign = f"+{spread:.{d}f}" if spread >= 0 else f"{spread:.{d}f}"
                price_display = (
                    f"💰 **Futures (CME):** `{fmt(price, d)}`\n"
                    f"🪙 **Spot (XAU):** `{fmt(spot, d)}` "
                    f"*(Spread: `{spread_sign}{unit}`)*"
                )
                if is_proxy:
                    spot_note = f"\n*Spot: {spot_source} (PAXG proxy)*"
                else:
                    spot_note = f"\n*Spot: {spot_source} (XAU/USD)*"
            else:
                log.warning(f"Spot/Futures spread too large ({spread_val}), ignoring spot")
                price_display = f"💰 **Futures Price:** `{fmt(price, d)}`"
        else:
            price_display = f"💰 **Futures Price:** `{fmt(price, d)}`"
    else:
        price_display = f"💰 **Price:** `{fmt(price, d)}`"

    # ─── 8. สร้าง Discord Embed ───
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")

    exp_short = (
        re.sub(r"/20(\d{2})$", r"/\1", front["expires_date"])
        if front["expires_date"] else ""
    )
    exp_suffix = f" • Exp {exp_short}" if exp_short else ""
    expiry_label = f"{front['code']} ({front['dte']}D){exp_suffix}"
    as_of_line = f"\n🗓️ **OI As-of:** `{trade_date}`" if trade_date else ""
    as_of_footer_short = (
        re.sub(r",?\s*20\d{2}$", "", trade_date).strip() if trade_date else ""
    )
    footer_as_of = f" • OI As-of {as_of_footer_short}" if as_of_footer_short else ""

    if key == "gold" and valid_spot is not None and spread is not None:
        adj = lambda v: (v - spread) if v is not None else None
        pine_block = (
            f"```pinescript\n"
            f"// {front['code']} ({front['dte']}D) — XAUUSD Spot (Fut {spread_sign})\n"
            f"fair_value = {fmt_pine(adj(max_pain), d)}  // Fut {fmt(max_pain, d)}\n"
            f"call_wall  = {fmt_pine(adj(call_wall), d)}  // Fut {fmt(call_wall, d)}\n"
            f"put_wall   = {fmt_pine(adj(put_wall), d)}  // Fut {fmt(put_wall, d)}\n"
            f"daily_high = {fmt_pine(adj(r_1d[1]), d)}  // Fut {fmt(r_1d[1], d)}\n"
            f"daily_low  = {fmt_pine(adj(r_1d[0]), d)}  // Fut {fmt(r_1d[0], d)}\n"
            f"```"
        )
    else:
        pine_block = (
            f"```pinescript\n"
            f"// {front['code']} ({front['dte']}D) — Futures-based levels\n"
            f"fair_value = {fmt_pine(max_pain, d)}  // Max Pain\n"
            f"call_wall  = {fmt_pine(call_wall, d)}\n"
            f"put_wall   = {fmt_pine(put_wall, d)}\n"
            f"daily_high = {fmt_pine(r_1d[1], d)}\n"
            f"daily_low  = {fmt_pine(r_1d[0], d)}\n"
            f"```"
        )

    embed = {
        "title": f"{cfg['icon']} {cfg['name']} — Options & Vol2Vol",
        "description": (
            f"อัปเดตข้อมูลตรงจาก **CME QuikStrike** | "
            f"เวลา: `{now}`\n"
            f"📅 **Expiry:** `{expiry_label}`"
            f"{as_of_line}"
        ),
        "color": cfg["color"],
        "fields": [
            {
                "name": "📍 KEY LEVELS",
                "value": (
                    f"{price_display}\n"
                    f"⚖️ **Max Pain:** `{fmt(max_pain, d)}`\n"
                    f"🟢 **Call Wall:** `{fmt(call_wall, d)}`{cw_oi_str}\n"
                    f"🔴 **Put Wall:** `{fmt(put_wall, d)}`{pw_oi_str}\n"
                    f"📈 **Volatility:** `{iv_pct}` "
                    f"(เหวี่ยง ±{fmt(r_1d[2], d)}{unit}/วัน)"
                    f"{flow_info}{fw_info}{spot_note}"
                ),
                "inline": False,
            },
            {
                "name": "📐 EXPECTED RANGES (±1σ ~68%)",
                "value": (
                    f"☀️ **1-Day:** `{fmt(r_1d[0], d)}` — "
                    f"`{fmt(r_1d[1], d)}`\n"
                    f"📅 **5-Day:** `{fmt(r_5d[0], d)}` — "
                    f"`{fmt(r_5d[1], d)}`\n"
                    f"🗓️ **30-Day:** `{fmt(r_30d[0], d)}` — "
                    f"`{fmt(r_30d[1], d)}`"
                ),
                "inline": False,
            },
            {
                "name": f"📊 OPEN INTEREST — {front['code']}",
                "value": chart if chart else "ไม่มีข้อมูล OI สำหรับ expiry นี้",
                "inline": False,
            },
            {
                "name": "📋 Pine Script (TradingView)",
                "value": pine_block,
                "inline": False,
            },
        ],
        "footer": {
            "text": (
                f"CME QuikStrike • {front['code']} ({front['dte']} DTE)"
                f"{footer_as_of}"
            )
        },
    }

    log.info(
        f"✅ {cfg['name']}: Price={fmt(price, d)}, "
        f"MaxPain={fmt(max_pain, d)}, "
        f"CW={fmt(call_wall, d)}{cw_oi_str}, PW={fmt(put_wall, d)}{pw_oi_str}, "
        f"PCR={pcr_str}, IV={iv_pct}, Expiry={front['code']}({front['dte']}DTE)"
    )
    return embed


# ══════════════════════════════════════════════════════
#  Error-Isolated Wrapper & Discord Sender
# ══════════════════════════════════════════════════════

def safe_process_asset(key):
    """Wrap process_asset → 1 asset ล้มเหลวไม่กระทบตัวอื่น."""
    try:
        embed = process_asset(key)
        if embed is None:
            return key, None, "No data returned"
        return key, embed, None
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        log.error(f"Fatal error processing {key}: {err}", exc_info=True)
        return key, None, err


def send_to_discord(embeds):
    """ส่ง embed ไป Discord webhook พร้อม rate-limit handling. คืนจำนวนที่ส่งสำเร็จ."""
    if not DISCORD_WEBHOOK_URL:
        log.warning("DISCORD_WEBHOOK_URL not set — skipping send")
        return 0

    session = make_session(retries=2, backoff=1.0)
    sent_count = 0

    for embed in embeds:
        title = embed.get("title", "?")
        try:
            resp = session.post(
                DISCORD_WEBHOOK_URL,
                json={"embeds": [embed]},
                timeout=15,
            )
            resp.raise_for_status()
            sent_count += 1
            log.info(f"✅ Sent: {title}")

            remaining = resp.headers.get("X-RateLimit-Remaining")
            if remaining is not None and int(remaining) < 2:
                reset_after = float(
                    resp.headers.get("X-RateLimit-Reset-After", 2)
                )
                log.info(f"Rate limit approaching, waiting {reset_after}s")
                time.sleep(reset_after)
            else:
                time.sleep(0.5)

        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if status == 429:
                retry_after = float(
                    e.response.headers.get("Retry-After", 5)
                )
                log.warning(
                    f"Discord rate-limited, waiting {retry_after}s ..."
                )
                time.sleep(retry_after)
                try:
                    resp2 = session.post(
                        DISCORD_WEBHOOK_URL,
                        json={"embeds": [embed]},
                        timeout=15,
                    )
                    resp2.raise_for_status()
                    sent_count += 1
                    log.info(f"✅ Sent (retry): {title}")
                except Exception as e2:
                    log.error(f"❌ Failed after retry: {title}: {e2}")
            else:
                body = (e.response.text[:200]
                        if e.response is not None else "")
                log.error(f"❌ Discord HTTP {status}: {title} — {body}")

        except Exception as e:
            log.error(f"❌ Discord send failed: {title}: {e}")

    return sent_count


# ══════════════════════════════════════════════════════
#  Entry Point
# ══════════════════════════════════════════════════════

def main():
    target = (
        sys.argv[1].lower()
        if len(sys.argv) > 1
        else os.environ.get("TARGET_ASSET", "gold").lower()
    )

    log.info(
        f"═══ CME Options Tracker v2.1 | Target: {target} | "
        f"{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} ═══"
    )

    results = {}
    failed = []

    if target == "all":
        # Concurrency=2 + jitter เพื่อลด rate-limit risk
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {}
            for key in ASSETS:
                time.sleep(random.uniform(0.5, 1.2))   # Jitter
                f = executor.submit(safe_process_asset, key)
                futures[f] = key

            for f in as_completed(futures):
                key, embed, err = f.result()
                if embed:
                    results[key] = embed
                else:
                    failed.append((key, err or "No data returned"))
                    log.warning(f"⚠️ {key}: {err}")
        # เรียงลำดับ embed ตาม ASSETS เสมอ
        embeds = [results[k] for k in ASSETS if k in results]
    else:
        key, embed, err = safe_process_asset(target)
        embeds = [embed] if embed else []
        if not embed:
            failed.append((target, err or "No data returned"))

    # สร้าง Warning Embed เมื่อมีสินทรัพย์ล้มเหลว (ไม่ให้ fail เงียบ)
    if failed:
        fail_lines = [f"• **{k}**: `{err[:120]}`" for k, err in failed]
        embeds.append({
            "title": "⚠️ แจ้งเตือน: ดึงข้อมูลบางสินทรัพย์ไม่สำเร็จ",
            "description": "\n".join(fail_lines)[:4000],
            "color": 15158332,
            "footer": {
                "text": f"CME Options Tracker v2.1 • {datetime.now(TZ).strftime('%Y-%m-%d %H:%M')}"
            },
        })

    # Report & Send
    total = len(ASSETS) if target == "all" else 1
    success_count = total - len(failed)
    log.info(
        f"Results: {success_count}/{total} success"
        + (f", failed: {[k for k, _ in failed]}" if failed else "")
    )

    if embeds:
        sent_count = send_to_discord(embeds)
        if DISCORD_WEBHOOK_URL and sent_count == 0:
            log.error("❌ Discord delivery failed for all embeds.")
            sys.exit(1)
        log.info(f"🏁 Done. Sent {sent_count}/{len(embeds)} embed(s).")
        if success_count == 0:
            sys.exit(1)
    else:
        log.error("❌ No embeds generated. Nothing sent to Discord.")
        sys.exit(1)


if __name__ == "__main__":
    main()
