"""
VARANTRADAR PRO - CANLI VERI, 5M BAR & OTO-PING KOPRUSU
TradingView Bulk Scanner + Yahoo 5m Barlari -> PythonAnywhere (V8 & Simulasyon Motoru)

Kullanim:
  Tek seferlik calistirma: python vr_live_bridge.py --once
  Surekli arka plan:       python vr_live_bridge.py
"""

import sys
import time
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None
import socket
socket.setdefaulttimeout(90)
import requests

def print_flush(*args, **kwargs):
    kwargs['flush'] = True
    print(*args, **kwargs)

VERDENT_URL = "https://varantradar-pro-8.verdent.app"
PA_URL = "https://varantradarpro.pythonanywhere.com"
AUTH_TOKEN = "pro8_sync"

def get_istanbul_time():
    if ZoneInfo:
        return datetime.now(ZoneInfo("Europe/Istanbul"))
    return datetime.now()

def _fetch_symbol_5m_bars(sym: str, date_str: str) -> list:
    clean_sym = sym.replace(".IS", "").strip()
    yf_sym = f"{clean_sym}.IS"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?interval=5m&range=2d"
    headers = {"User-Agent": "Mozilla/5.0"}
    bars = []
    try:
        r = requests.get(url, headers=headers, timeout=5)
        if r.status_code != 200:
            return []
        result = (r.json().get("chart", {}).get("result") or [None])[0]
        if not result:
            return []
        timestamps = result.get("timestamp") or []
        quote = (result.get("indicators", {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []
        tz = ZoneInfo("Europe/Istanbul") if ZoneInfo else None
        for idx, ts in enumerate(timestamps):
            if ts is None:
                continue
            o, h, l, c = opens[idx], highs[idx], lows[idx], closes[idx]
            v = vols[idx] if idx < len(vols) and vols[idx] is not None else 0
            if None in (o, h, l, c) or min(o, h, l, c) <= 0:
                continue
            dt = datetime.fromtimestamp(float(ts), tz) if tz else datetime.fromtimestamp(float(ts))
            if dt.strftime("%Y-%m-%d") != date_str:
                continue
            bars.append({
                "date_str": date_str,
                "timestamp": dt.replace(second=0, microsecond=0).isoformat(),
                "symbol": yf_sym,
                "open": round(float(o), 4),
                "high": round(float(h), 4),
                "low": round(float(l), 4),
                "close": round(float(c), 4),
                "volume": float(v),
                "source": "yahoo_bridge"
            })
    except Exception:
        return []
    return bars

def fetch_intraday_bars_batch(dash_data: dict, date_str: str, max_symbols: int = 25) -> list:
    target_syms = []
    seen = set()
    for grp in ("tavan_adaylari", "opportunities", "opportunities_1h"):
        for item in (dash_data.get(grp) or []):
            s = (item.get("symbol") or item.get("Symbol") or "").replace(".IS", "").strip()
            if s and s not in seen:
                target_syms.append(s)
                seen.add(s)
    stats = dash_data.get("all_symbols_stats") or {}
    if isinstance(stats, dict):
        ranked = sorted(
            stats.items(),
            key=lambda kv: (float((kv[1] or {}).get("Score") or 0), float((kv[1] or {}).get("Money_Volume") or 0)),
            reverse=True
        )
        for s_raw, st in ranked:
            s = s_raw.replace(".IS", "").strip()
            if not s or s in seen:
                continue
            sc = float((st or {}).get("Score") or 0)
            vp = float((st or {}).get("Vol_Multiplier") or 0)
            if sc >= 85.0 or vp >= 1.1:
                target_syms.append(s)
                seen.add(s)
            if len(target_syms) >= max_symbols:
                break
    target_syms = target_syms[:max_symbols]
    if not target_syms:
        return []
    all_bars = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_fetch_symbol_5m_bars, sym, date_str): sym for sym in target_syms}
        for fut in as_completed(futures):
            try:
                all_bars.extend(fut.result() or [])
            except Exception:
                pass
    return all_bars

def sync_once():
    now = get_istanbul_time()
    t_str = now.strftime("%H:%M:%S")
    date_str = now.strftime("%Y-%m-%d")

    session = requests.Session()
    dash_data = None
    xu100_change = None
    v8_bo_data = None
    symbols_count = 0
    data_source = "TradingView"

    # 1. Birincil Kaynak: TradingView Bulk Provider (High_1M, EMA50/200, VWAP, Vol_Pace, Score tam veri)
    try:
        from data.providers.tradingview_provider import TradingViewBulkProvider
        tv = TradingViewBulkProvider()
        fresh_tv = tv.build_dashboard_data()
        if fresh_tv and len(fresh_tv.get("all_symbols_stats", {})) >= 50:
            dash_data = fresh_tv
            symbols_count = len(dash_data.get("all_symbols_stats", {}))
            xu100_change = dash_data.get("xu100_change")
    except Exception as e_tv:
        print_flush(f"[{t_str}] [BILGI] TradingView birincil veri hatasi ({e_tv}), Verdent deneniyor...")

    # 2. Verdent'ten opsiyonel V8 kirilim sinyallerini al (varsa birlestir; TV yoksa fallback)
    try:
        r_log = session.post(f"{VERDENT_URL}/login", json={"username": "nebioglur", "password": "123"}, timeout=4)
        if r_log.status_code == 200:
            try:
                r_v8 = session.get(f"{VERDENT_URL}/api/v8/radar/breakout", timeout=4)
                if r_v8.status_code == 200:
                    v8_bo_data = r_v8.json()
            except Exception:
                pass
            if not dash_data or symbols_count < 50:
                r_dash = session.get(f"{VERDENT_URL}/api/dashboard_init", timeout=10)
                if r_dash.status_code == 200:
                    dash_json = r_dash.json()
                    cand_data = dash_json.get("dashboard_data", {})
                    if cand_data and len(cand_data.get("all_symbols_stats", {})) >= 50:
                        dash_data = cand_data
                        data_source = "Verdent"
                        xu100_change = dash_json.get("xu100_change")
                        symbols_count = len(dash_data.get("all_symbols_stats", {}))
    except Exception:
        pass

    if not dash_data or symbols_count == 0:
        print_flush(f"[{t_str}] [KRITIK HATA] Hiçbir kaynaktan hisse verisi temin edilemedi!")
        return False

    # Verdent'ten gelen eski (Eylül 2026 / bayat) rejim verilerini temizle
    if "v8_market_regime" in dash_data:
        vmr = dash_data.get("v8_market_regime") or {}
        if vmr.get("stale") or "2026-09" in str(vmr.get("timestamp") or ""):
            dash_data.pop("v8_market_regime", None)

    # 3. Canli BIST 100 Endeksini Yahoo / Is Yatirim'dan dogrula
    live_xu100 = None
    try:
        r_yf = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/XU100.IS?interval=1d&range=2d", headers={'User-Agent': 'Mozilla/5.0'}, timeout=(3, 5))
        if r_yf.status_code == 200:
            meta = r_yf.json()["chart"]["result"][0]["meta"]
            p = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose")
            if p and prev:
                live_xu100 = round(((p - prev) / prev) * 100, 2)
    except Exception:
        pass

    if live_xu100 is not None:
        xu100_change = live_xu100
        dash_data["xu100_change"] = xu100_change
        print_flush(f"[{t_str}] [CANLI XU100 DOGRULANDI] %{xu100_change:+.2f}")

    # 4. Aday & Lider hisseler icin gercek Yahoo 5m barlarini paralel indir (PA Yahoo 429 engelini asar)
    intraday_bars = []
    if now.weekday() < 5 and 10 <= now.hour <= 18:
        intraday_bars = fetch_intraday_bars_batch(dash_data, date_str, max_symbols=25)
        print_flush(f"[{t_str}] [5M BAR KOPRUSU] {len(intraday_bars)} adet gercek 5m bar hazirlandi.")

    dash_data["cache_date"] = date_str
    dash_data["last_sync_time"] = t_str[:5]
    dash_data["last_updated"] = t_str[:5]

    try:
        with open("dashboard_cache.json", "w", encoding="utf-8") as f_c:
            json.dump(dash_data, f_c, ensure_ascii=False)
        if os.path.exists("data/cache"):
            with open("data/cache/dashboard_cache.json", "w", encoding="utf-8") as f_c2:
                json.dump(dash_data, f_c2, ensure_ascii=False)
    except Exception as e_sc:
        print_flush(f"[{t_str}] [UYARI] Yerel dashboard_cache.json yazilamadi: {e_sc}")

    payload = {
        "token": AUTH_TOKEN,
        "dashboard_data": dash_data,
        "v8_breakout_data": v8_bo_data,
        "xu100_change": xu100_change,
        "intraday_bars": intraday_bars
    }

    try:
        import gzip
        raw_bytes = json.dumps(payload).encode('utf-8')
        comp_bytes = gzip.compress(raw_bytes)
        r_push = requests.post(
            f"{PA_URL}/api/system/push_market_data?token={AUTH_TOKEN}",
            data=comp_bytes,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            timeout=(15, 60)
        )
        if r_push.status_code == 200:
            res = r_push.json()
            regime = dash_data.get("v8_market_regime", {}).get("regime", "NEUTRAL")
            print_flush(f"[{t_str}] [OK] {symbols_count} Hisse Senkronize Edildi ({data_source}) | Rejim: {regime} | PA Simulasyon: {res.get('simulation', {}).get('status')}")
            return True
        else:
            print_flush(f"[{t_str}] [HATA] PA push basarisiz (HTTP {r_push.status_code}): {r_push.text[:120]}")
            return False
    except Exception as e:
        print_flush(f"[{t_str}] [HATA] PA baglanti hatasi: {e}")
        return False

def main():
    print_flush("=" * 65)
    print_flush("  VARANTRADAR PRO - CANLI VERI & OTO-PING KOPRUSU")
    print_flush(f"  Kaynak: {VERDENT_URL}")
    print_flush(f"  Hedef:  {PA_URL}")
    print_flush("=" * 65)

    if "--once" in sys.argv:
        print_flush("\n-> Tek seferlik senkronizasyon baslatiliyor...")
        ok = sync_once()
        sys.exit(0 if ok else 1)

    print_flush("\n-> Surekli arka plan modu aktif (Piyasa saatlerinde her 8 dakikada bir).")
    print_flush("   Durdurmak icin Ctrl+C tusuna basin.\n")

    while True:
        try:
            now = get_istanbul_time()
            weekday = now.weekday() < 5
            hour = now.hour
            minute = now.minute

            # Seans araligi: 09:50 - 18:15 (Pzt - Cuma)
            in_session = weekday and ((hour == 9 and minute >= 50) or (10 <= hour < 18) or (hour == 18 and minute <= 15))

            # Seans ici canli veri: 3 dakikada bir (180 saniye), Seans disi: 5 dakikada bir (300 saniye)
            interval = 180 if in_session else 300

            if in_session:
                print_flush(f"[SEANS AKTIF] Veri senkronizasyonu yapiliyor ({now.strftime('%H:%M:%S')})...")
            else:
                print_flush(f"[SEANS DISI / UYKU ONLEME] Ping gonderiliyor ({now.strftime('%H:%M:%S')})...")

            sync_once()

        except KeyboardInterrupt:
            print_flush("\nKullanici tarafindan durduruldu.")
            break
        except Exception as e:
            print_flush(f"[DONGU HATASI] {e}")

        time.sleep(interval)

if __name__ == "__main__":
    main()
