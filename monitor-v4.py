#!/usr/bin/env python3
"""
Kripto Telegram Monitor v4 — ÇOK COİNLİ / SÜREKLİ SERVİS (systemd)
===================================================================
Coin'e bağımsız. Hangi coin'i izleyeceği config.json'dan gelir.
Aynı sunucuda birden fazla coin için ayrı klasör + ayrı servis kurulabilir.

  /opt/kgen-monitor   → config.json içinde symbol: KGENUSDT   → servis: kgen-monitor
  /opt/grass-monitor  → config.json içinde symbol: GRASSUSDT  → servis: grass-monitor

Sürekli çalışır. Cron'a gerek yok.

YENİ ÖZELLİKLER (v3):
  • Kümülatif drift alarmı (30dk / 1s / 4s pencereleri)
  • Ardışık mum sayacı (yavaş kanama tespiti)
  • Zirveden geri çekilme (trailing drawdown)
  • Likidasyon yakınlık bantları (mutlak fiyat)
  • Gerçek likidasyonlar (WebSocket forceOrder — API key gerekmez)
  • Telegram komutları (/durum /rapor /alarm /liqfiyat /bilgi ...)
  • Haftalık özet (Pazartesi 03:00 TR)
  • 4 saatlik raporda funding flip + long/short değişimi

KURULUM:
  python3 monitor.py --install     → systemd servisini kurar ve başlatır
  python3 monitor.py --test        → tek seferlik test çalıştırması
  python3 monitor.py               → ön planda çalıştır (debug)
"""

import os
import sys
import json
import time
import threading
import datetime as dt
import requests
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import websocket  # websocket-client
    HAS_WS = True
except ImportError:
    HAS_WS = False

# ============================================================
# YOLLAR
# ============================================================
SCRIPT_DIR = Path(__file__).parent.resolve()
SCRIPT_PATH = Path(__file__).resolve()
CONFIG_FILE = SCRIPT_DIR / 'config.json'
STATE_FILE = SCRIPT_DIR / 'state' / 'state.json'
TR_TZ = ZoneInfo('Europe/Istanbul')

# --- Coin ayarları config.json'dan doldurulur (load_config sonrası) ---
SYMBOL = 'KGENUSDT'
SYMBOL_LOWER = 'kgenusdt'
COINGECKO_ID = 'kgen'
COIN_NAME = 'KGEN'
PRICE_DEC = 5
SERVICE_NAME = 'kgen-monitor'
SERVICE_FILE = Path('/etc/systemd/system') / f'{SERVICE_NAME}.service'

def apply_coin_settings(cfg):
    """config.json'daki coin ayarlarını global sabitlere aktarır."""
    global SYMBOL, SYMBOL_LOWER, COINGECKO_ID, COIN_NAME, PRICE_DEC
    global SERVICE_NAME, SERVICE_FILE
    SYMBOL = str(cfg.get('symbol', 'KGENUSDT')).upper()
    SYMBOL_LOWER = SYMBOL.lower()
    COINGECKO_ID = str(cfg.get('coingecko_id', 'kgen')).lower()
    COIN_NAME = str(cfg.get('coin_name', SYMBOL.replace('USDT', ''))).upper()
    try:
        PRICE_DEC = int(cfg.get('price_decimals', 5))
    except:
        PRICE_DEC = 5
    SERVICE_NAME = str(cfg.get('service_name', f'{COIN_NAME.lower()}-monitor'))
    SERVICE_FILE = Path('/etc/systemd/system') / f'{SERVICE_NAME}.service'

# ============================================================
# VARSAYILAN EŞİKLER
# ============================================================
DEFAULT_THRESHOLDS = {
    "drift_30m": 3.0,
    "drift_1h": 5.0,
    "drift_4h": 8.0,
    "streak_candles": 6,
    "streak_min_move": 1.5,
    "drawdown_levels": [5, 8, 12],
    "whale_huge": 5000,
    "liq_big": 2000,
    "price_spike": 3.0,
    "volume_spike_x": 3.0
}

DEFAULT_LIQ_BANDS = [0.1500, 0.1430, 0.1370]

CFG_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()

# ============================================================
# LOG
# ============================================================
def log(msg):
    print(f'[{dt.datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S")}] {msg}', flush=True)

def now_tr():
    return dt.datetime.now(TR_TZ)

def fmt_usd(v):
    try:
        v = float(v)
    except:
        return '$0'
    if v >= 1_000_000:
        return f'${v/1_000_000:.2f}M'
    if v >= 1_000:
        return f'${v/1_000:.2f}K'
    return f'${v:.2f}'

def fmt_pnl(v):
    """PnL'i doğru işaretle biçimlendir: +$12.34 / -$12.34"""
    try:
        v = float(v)
    except:
        return '$0.00'
    return f'{"+" if v >= 0 else "-"}${abs(v):.2f}'

def fmt_price(v, dec=None):
    if dec is None:
        dec = PRICE_DEC
    try:
        return f'{float(v):.{dec}f}'
    except:
        return '?'

# ============================================================
# CONFIG
# ============================================================
def make_example_config():
    return {
        "coin_name": "KGEN",
        "symbol": "KGENUSDT",
        "coingecko_id": "kgen",
        "price_decimals": 5,
        "service_name": "kgen-monitor",
        "tg_token": "BURAYA_TELEGRAM_BOT_TOKEN",
        "tg_chat": "BURAYA_TELEGRAM_CHAT_ID",
        "pos_entry": 0.1663,
        "pos_qty": 39120,
        "pos_margin": 2840.67,
        "pos_target": 0.25,
        "liq_price": 0.1210,
        "liq_bands": DEFAULT_LIQ_BANDS,
        "alarms": [],
        "thresholds": DEFAULT_THRESHOLDS
    }

def load_config():
    if not CONFIG_FILE.exists():
        with open(CONFIG_FILE, 'w') as f:
            json.dump(make_example_config(), f, indent=2)
        log(f'⚠️  config.json yok, örnek oluşturuldu: {CONFIG_FILE}')
        log('⚠️  Düzenle ve tekrar çalıştır.')
        sys.exit(1)
    with open(CONFIG_FILE) as f:
        cfg = json.load(f)
    # Eksik alanları varsayılanla doldur (eski config'lerle uyum)
    changed = False
    if 'liq_price' not in cfg:
        cfg['liq_price'] = 0.1210
        changed = True
    if 'liq_bands' not in cfg:
        cfg['liq_bands'] = list(DEFAULT_LIQ_BANDS)
        changed = True
    if 'thresholds' not in cfg:
        cfg['thresholds'] = dict(DEFAULT_THRESHOLDS)
        changed = True
    else:
        for k, v in DEFAULT_THRESHOLDS.items():
            if k not in cfg['thresholds']:
                cfg['thresholds'][k] = v
                changed = True
    if 'alarms' not in cfg:
        cfg['alarms'] = []
        changed = True
    # --- Coin alanları (eski config'lerle uyum) ---
    if 'symbol' not in cfg:
        cfg['symbol'] = 'KGENUSDT'
        changed = True
    if 'coin_name' not in cfg:
        cfg['coin_name'] = str(cfg['symbol']).upper().replace('USDT', '')
        changed = True
    if 'coingecko_id' not in cfg:
        cfg['coingecko_id'] = str(cfg['coin_name']).lower()
        changed = True
    if 'price_decimals' not in cfg:
        cfg['price_decimals'] = 5
        changed = True
    if 'service_name' not in cfg:
        cfg['service_name'] = f"{str(cfg['coin_name']).lower()}-monitor"
        changed = True
    if changed:
        save_config(cfg)
        log('ℹ️  config.json yeni alanlarla güncellendi')
    apply_coin_settings(cfg)
    return cfg

def save_config(cfg):
    with CFG_LOCK:
        tmp = CONFIG_FILE.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump(cfg, f, indent=2)
        tmp.replace(CONFIG_FILE)

CFG = {}

def T(key):
    """Eşik değeri oku"""
    return CFG.get('thresholds', {}).get(key, DEFAULT_THRESHOLDS.get(key))

# ============================================================
# STATE
# ============================================================
def blank_state():
    return {
        'last_4h_report': None,
        'last_daily_report': None,
        'last_weekly_report': None,
        'fired_alarms': [],
        'reported_whales': [],
        'reported_liqs': [],
        'drift_cooldown': {},
        'streak_cooldown': 0,
        'drawdown_fired': [],
        'recovery_fired': [],
        'liq_band_fired': {},
        'last_funding_rate': None,
        'last_ls_ratio': None,
        'tg_offset': 0,
        'session_start': time.time(),
        'week_start_pnl': None,
        'alert_counter': {},
    }

def load_state():
    if not STATE_FILE.exists():
        return blank_state()
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        base = blank_state()
        base.update(s)
        return base
    except Exception as e:
        log(f'State okunamadı ({e}) — sıfırdan başlıyorum')
        return blank_state()

def save_state(s):
    with STATE_LOCK:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump(s, f, indent=2)
        tmp.replace(STATE_FILE)

STATE = {}

# ============================================================
# TELEGRAM
# ============================================================
def tg_send(text, silent=False):
    token = CFG.get('tg_token', '')
    chat = CFG.get('tg_chat', '')
    if not token or not chat or 'BURAYA' in str(token):
        log('⚠️  Telegram ayarı yok — mesaj atlandı')
        return False
    try:
        r = requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={
                'chat_id': chat,
                'text': text,
                'parse_mode': 'HTML',
                'disable_web_page_preview': True,
                'disable_notification': silent
            }, timeout=15)
        j = r.json()
        if not j.get('ok'):
            log(f'❌ TG hata: {r.text[:200]}')
            return False
        return True
    except Exception as e:
        log(f'❌ TG istisna: {e}')
        return False

def tg_get_updates(offset, timeout=25):
    token = CFG.get('tg_token', '')
    if not token or 'BURAYA' in str(token):
        return []
    try:
        r = requests.get(
            f'https://api.telegram.org/bot{token}/getUpdates',
            params={'offset': offset, 'timeout': timeout},
            timeout=timeout + 10)
        j = r.json()
        if j.get('ok'):
            return j.get('result', [])
    except Exception:
        pass
    return []

# ============================================================
# BINANCE REST
# ============================================================
BFAPI = 'https://fapi.binance.com'

def bget(path, params=None, quiet=False):
    try:
        r = requests.get(f'{BFAPI}{path}', params=params or {}, timeout=12)
        if r.status_code == 200:
            return r.json()
        if not quiet:
            log(f'Binance {path} HTTP {r.status_code}: {r.text[:120]}')
    except Exception as e:
        if not quiet:
            log(f'Binance {path} hata: {e}')
    return None

def get_price():
    d = bget('/fapi/v1/ticker/price', {'symbol': SYMBOL})
    try:
        return float(d['price']) if d else None
    except:
        return None

def get_24h_stats():
    return bget('/fapi/v1/ticker/24hr', {'symbol': SYMBOL})

def get_funding():
    return bget('/fapi/v1/premiumIndex', {'symbol': SYMBOL})

def get_klines(interval, limit=100):
    return bget('/fapi/v1/klines', {'symbol': SYMBOL, 'interval': interval, 'limit': limit})

def get_long_short():
    d = bget('/futures/data/topLongShortAccountRatio',
             {'symbol': SYMBOL, 'period': '5m', 'limit': 1})
    return d[0] if d else None

def get_agg_trades(start_ms, end_ms, limit=1000):
    return bget('/fapi/v1/aggTrades', {
        'symbol': SYMBOL, 'startTime': start_ms,
        'endTime': end_ms, 'limit': limit})

def get_market_cap():
    try:
        r = requests.get(
            f'https://api.coingecko.com/api/v3/coins/{COINGECKO_ID}',
            params={'localization': 'false', 'tickers': 'false',
                    'community_data': 'false', 'developer_data': 'false'},
            timeout=12)
        if r.status_code == 200:
            md = r.json().get('market_data', {})
            return {
                'mcap': md.get('market_cap', {}).get('usd', 0),
                'fdv': md.get('fully_diluted_valuation', {}).get('usd', 0),
                'supply_circ': md.get('circulating_supply', 0),
                'rank': md.get('market_cap_rank', 0),
                'source': 'coingecko'
            }
    except Exception as e:
        log(f'CoinGecko hata: {e}')
    p = get_price()
    if p:
        return {'mcap': p * 200_000_000, 'fdv': p * 1_000_000_000,
                'supply_circ': 200_000_000, 'rank': 0, 'source': 'fallback'}
    return None

# ============================================================
# POZİSYON HESAPLARI
# ============================================================
def calc_pnl(price):
    entry = float(CFG.get('pos_entry', 0))
    qty = float(CFG.get('pos_qty', 0))
    return (price - entry) * qty

def calc_roe(price):
    margin = float(CFG.get('pos_margin', 0))
    if margin <= 0:
        return 0.0
    return (calc_pnl(price) / margin) * 100

def liq_distance_pct(price):
    liq = float(CFG.get('liq_price', 0))
    if liq <= 0 or price <= 0:
        return None
    return ((price - liq) / price) * 100

def alert_count(key):
    STATE.setdefault('alert_counter', {})
    STATE['alert_counter'][key] = STATE['alert_counter'].get(key, 0) + 1

# ============================================================
# HAREKET TESPİTİ — DRIFT / STREAK / DRAWDOWN
# ============================================================
def analyze_movement(klines):
    """klines: 5m mumlar, eskiden yeniye. Tespit edilen sinyalleri döndürür."""
    signals = []
    if not klines or len(klines) < 12:
        return signals

    now = time.time()
    closes = [float(k[4]) for k in klines]
    opens = [float(k[1]) for k in klines]
    highs = [float(k[2]) for k in klines]
    lows = [float(k[3]) for k in klines]
    current = closes[-1]

    # ---------- 1) KÜMÜLATİF DRIFT ----------
    windows = [
        ('30m', 6, T('drift_30m'), 1800, '30 dakika'),
        ('1h', 12, T('drift_1h'), 3600, '1 saat'),
        ('4h', 48, T('drift_4h'), 7200, '4 saat'),
    ]
    cooldowns = STATE.setdefault('drift_cooldown', {})
    for name, bars, threshold, cooldown_sec, label in windows:
        if len(klines) < bars:
            continue
        window_open = opens[-bars]
        if window_open <= 0:
            continue
        change = ((current - window_open) / window_open) * 100
        if abs(change) < threshold:
            continue
        direction = 'up' if change > 0 else 'down'
        ck = f'{name}_{direction}'
        if now - cooldowns.get(ck, 0) < cooldown_sec:
            continue
        cooldowns[ck] = now
        arrow = '📈' if change > 0 else '📉'
        signals.append({
            'kind': 'drift',
            'text': f'{arrow} <b>{label}</b> içinde <b>{change:+.2f}%</b> '
                    f'({fmt_price(window_open)} → {fmt_price(current)})'
        })
        alert_count('drift')

    # ---------- 2) ARDIŞIK MUM SAYACI ----------
    streak_needed = int(T('streak_candles'))
    min_move = float(T('streak_min_move'))
    if now - STATE.get('streak_cooldown', 0) > 1800:
        # Son mumdan geriye doğru aynı yönde kaç mum var?
        def candle_dir(i):
            if closes[i] > opens[i]:
                return 1
            if closes[i] < opens[i]:
                return -1
            return 0
        last_dir = candle_dir(len(klines) - 1)
        if last_dir != 0:
            streak = 1
            i = len(klines) - 2
            while i >= 0 and candle_dir(i) == last_dir:
                streak += 1
                i -= 1
            if streak >= streak_needed:
                span_open = opens[len(klines) - streak]
                if span_open > 0:
                    total_move = ((current - span_open) / span_open) * 100
                    if abs(total_move) >= min_move:
                        STATE['streak_cooldown'] = now
                        word = 'yeşil' if last_dir > 0 else 'kırmızı'
                        emoji = '🟢' if last_dir > 0 else '🔴'
                        minutes = streak * 5
                        signals.append({
                            'kind': 'streak',
                            'text': f'{emoji} <b>{streak} mum</b> üst üste {word} '
                                    f'({minutes} dakika kesintisiz) · toplam <b>{total_move:+.2f}%</b>'
                        })
                        alert_count('streak')

    # ---------- 3) ZİRVEDEN GERİ ÇEKİLME / DİPTEN TOPARLANMA ----------
    period_high = max(highs)
    period_low = min(lows)
    levels = T('drawdown_levels') or [5, 8, 12]

    dd_fired = STATE.setdefault('drawdown_fired', [])
    rec_fired = STATE.setdefault('recovery_fired', [])

    # Yeni zirve yapıldıysa geri çekilme kademelerini sıfırla
    if current >= period_high * 0.999:
        if dd_fired:
            STATE['drawdown_fired'] = []
            dd_fired = STATE['drawdown_fired']
    if current <= period_low * 1.001:
        if rec_fired:
            STATE['recovery_fired'] = []
            rec_fired = STATE['recovery_fired']

    if period_high > 0:
        dd = ((period_high - current) / period_high) * 100
        reached = [lvl for lvl in levels if dd >= lvl]
        if reached:
            highest = max(reached)
            if highest not in dd_fired:
                # Bu kademe ve altındakileri işaretle — tekrar çalmasın
                for lvl in reached:
                    if lvl not in dd_fired:
                        dd_fired.append(lvl)
                signals.append({
                    'kind': 'drawdown',
                    'text': f'🔻 4 saatlik zirveden <b>-{dd:.2f}%</b> geri çekilme '
                            f'(tepe {fmt_price(period_high)} → {fmt_price(current)})'
                })
                alert_count('drawdown')

    if period_low > 0:
        rec = ((current - period_low) / period_low) * 100
        reached = [lvl for lvl in levels if rec >= lvl]
        if reached:
            highest = max(reached)
            if highest not in rec_fired:
                for lvl in reached:
                    if lvl not in rec_fired:
                        rec_fired.append(lvl)
                signals.append({
                    'kind': 'recovery',
                    'text': f'🔺 4 saatlik dipten <b>+{rec:.2f}%</b> toparlanma '
                            f'(dip {fmt_price(period_low)} → {fmt_price(current)})'
                })
                alert_count('recovery')

    # ---------- 4) ANİ SPIKE (eski davranış korunuyor) ----------
    try:
        o = opens[-1]
        c = closes[-1]
        if o > 0:
            spike = ((c - o) / o) * 100
            if abs(spike) >= float(T('price_spike')):
                ck = 'spike_' + str(klines[-1][0])
                cds = STATE.setdefault('drift_cooldown', {})
                if ck not in cds:
                    cds[ck] = now
                    arrow = '🚀' if spike > 0 else '⚡'
                    signals.append({
                        'kind': 'spike',
                        'text': f'{arrow} Son 5 dakikada <b>{spike:+.2f}%</b> ani hareket'
                    })
                    alert_count('spike')
        # Hacim spike
        vols = [float(k[5]) for k in klines]
        if len(vols) >= 13:
            last_vol = vols[-1]
            avg_vol = sum(vols[-13:-1]) / 12
            if avg_vol > 0 and last_vol >= avg_vol * float(T('volume_spike_x')):
                ck = 'vol_' + str(klines[-1][0])
                cds = STATE.setdefault('drift_cooldown', {})
                if ck not in cds:
                    cds[ck] = now
                    mult = last_vol / avg_vol
                    signals.append({
                        'kind': 'volume',
                        'text': f'📊 Hacim normalin <b>{mult:.1f}x</b>\'i '
                                f'(son 5 dakika)'
                    })
                    alert_count('volume')
    except Exception:
        pass

    # Eski cooldown kayıtlarını temizle (state şişmesin)
    cds = STATE.get('drift_cooldown', {})
    if len(cds) > 80:
        items = sorted(cds.items(), key=lambda kv: kv[1])
        STATE['drift_cooldown'] = dict(items[-40:])

    return signals

def send_movement_alert(signals, price):
    """Birden çok sinyali TEK mesajda gönder."""
    if not signals:
        return
    pnl = calc_pnl(price)
    roe = calc_roe(price)
    ld = liq_distance_pct(price)

    msg = f'⚠️ <b>{COIN_NAME} HAREKET UYARISI</b>\n'
    msg += f'<i>{now_tr().strftime("%d.%m.%Y · %H:%M")}</i>\n'
    msg += '━━━━━━━━━━━━━━━━━\n\n'
    for s in signals:
        msg += f'• {s["text"]}\n'
    msg += f'\n💵 Anlık: <b>${fmt_price(price)}</b>\n'
    msg += f'💰 PnL: <b>{fmt_pnl(pnl)}</b> · ROE: <b>{roe:+.2f}%</b>\n'
    if ld is not None:
        msg += f'🛡 Liq mesafesi: <b>{ld:.1f}%</b> (${fmt_price(CFG.get("liq_price"))})'
    tg_send(msg)
    kinds = ','.join(s['kind'] for s in signals)
    log(f'⚠️  Hareket uyarısı gönderildi: {kinds}')

# ============================================================
# LİKİDASYON YAKINLIK BANTLARI
# ============================================================
def check_liq_bands(price):
    bands = CFG.get('liq_bands') or DEFAULT_LIQ_BANDS
    try:
        bands = sorted([float(b) for b in bands], reverse=True)
    except:
        return
    if len(bands) < 1:
        return

    labels = ['🟡 BİLGİ', '🟠 DİKKAT', '🔴 ACİL']
    now = time.time()
    fired = STATE.setdefault('liq_band_fired', {})

    # 1) Fiyat toparlandıysa bantları yeniden kur (%2 marj ile)
    for idx, band in enumerate(bands):
        key = f'band_{idx}'
        if fired.get(key) and price > band * 1.02:
            fired[key] = 0

    # 2) Geçilen bantlardan EN KRİTİĞİNİ bul (bantlar büyükten küçüğe sıralı)
    crossed = [(idx, b) for idx, b in enumerate(bands) if price <= b]
    if not crossed:
        return
    idx, band = crossed[-1]  # en derin/en kritik bant
    key = f'band_{idx}'
    label = labels[idx] if idx < len(labels) else '⚠️ UYARI'
    is_urgent = (idx == len(bands) - 1)

    last = fired.get(key, 0)
    # Acil bant 30 dk'da bir tekrarlar, diğerleri bir kez
    repeat_ok = is_urgent and last and (now - last > 1800)
    if last and not repeat_ok:
        return

    fired[key] = now
    pnl = calc_pnl(price)
    roe = calc_roe(price)
    liq = float(CFG.get('liq_price', 0))
    dist = liq_distance_pct(price)

    msg = f'{label} <b>LİKİDASYON YAKINLIĞI</b>\n'
    msg += '━━━━━━━━━━━━━━━━━\n\n'
    msg += f'📉 Fiyat <b>${fmt_price(band)}</b> bandının altına indi\n'
    msg += f'💵 Anlık: <b>${fmt_price(price)}</b>\n'
    msg += f'☠️ Liq fiyatı: <b>${fmt_price(liq)}</b>\n'
    if dist is not None:
        msg += f'📏 Mesafe: <b>{dist:.1f}%</b>\n'
    msg += f'\n💰 PnL: <b>{fmt_pnl(pnl)}</b> · ROE: <b>{roe:+.2f}%</b>'
    if is_urgent:
        msg += '\n\n🚨 <b>Acil bölgedesin — pozisyonu gözden geçir.</b>'
    tg_send(msg)
    log(f'🛡 Liq bant uyarısı: {band}')
    alert_count('liq_band')

# ============================================================
# FİYAT / PnL ALARMLARI
# ============================================================
def check_alarms(price):
    alarms = CFG.get('alarms') or []
    if not alarms:
        return
    pnl = calc_pnl(price)
    fired = STATE.setdefault('fired_alarms', [])
    changed = False
    for a in alarms:
        try:
            atype = a.get('type')
            target = float(a.get('target'))
        except:
            continue
        key = f'{atype}:{target}'
        if key in fired:
            continue
        hit = False
        if atype == 'up' and price >= target:
            hit = True
        elif atype == 'down' and price <= target:
            hit = True
        elif atype == 'pnl':
            if target >= 0 and pnl >= target:
                hit = True
            elif target < 0 and pnl <= target:
                hit = True
        if hit:
            if atype == 'pnl':
                msg = (f'🚨 <b>{COIN_NAME} ALARM</b>\n\n'
                       f'💰 PnL hedefi: <b>{"+" if target>=0 else "-"}${abs(target):.2f}</b>\n'
                       f'📊 Anlık PnL: <b>{fmt_pnl(pnl)}</b>\n'
                       f'💵 Fiyat: <b>${fmt_price(price)}</b>\n'
                       f'⏰ {now_tr().strftime("%H:%M:%S")}')
            else:
                arrow = '📈' if atype == 'up' else '📉'
                action = 'yukarı geçti' if atype == 'up' else 'aşağı düştü'
                msg = (f'🚨 <b>{COIN_NAME} ALARM</b>\n\n'
                       f'{arrow} Fiyat <b>{action}</b>\n'
                       f'🎯 Hedef: <b>${fmt_price(target)}</b>\n'
                       f'💵 Anlık: <b>${fmt_price(price)}</b>\n'
                       f'⏰ {now_tr().strftime("%H:%M:%S")}')
            tg_send(msg)
            fired.append(key)
            changed = True
            log(f'🔔 Alarm tetiklendi: {key}')
            alert_count('alarm')
    if changed:
        STATE['fired_alarms'] = fired

# ============================================================
# BALİNA TESPİTİ (REST yedek — WS ana kaynak)
# ============================================================
def check_whales_rest():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - 3 * 60 * 1000
    trades = get_agg_trades(start_ms, end_ms, 1000) or []
    threshold = float(T('whale_huge'))
    reported = set(STATE.setdefault('reported_whales', []))
    new_list = list(reported)
    for t in trades:
        tid = str(t.get('a', ''))
        if tid in reported:
            continue
        try:
            p = float(t['p']); q = float(t['q'])
            value = p * q
            if value >= threshold:
                is_sell = t.get('m', False)
                emoji = '🔴' if is_sell else '🟢'
                side = 'SATIŞ' if is_sell else 'ALIŞ'
                tt = int(t.get('T', end_ms))
                tg_send(f'🐋 <b>{COIN_NAME} SÜPER BALİNA</b>\n\n'
                        f'{emoji} <b>{side}</b>\n'
                        f'💰 Değer: <b>{fmt_usd(value)}</b>\n'
                        f'💵 Fiyat: <b>${fmt_price(p)}</b>\n'
                        f'📦 Miktar: {q:,.0f} {COIN_NAME}\n'
                        f'⏰ {dt.datetime.fromtimestamp(tt/1000, TR_TZ).strftime("%H:%M:%S")}')
                log(f'🐋 Balina: {side} {fmt_usd(value)}')
                alert_count('whale')
            new_list.append(tid)
        except Exception:
            continue
    STATE['reported_whales'] = new_list[-800:]

# ============================================================
# WEBSOCKET — GERÇEK LİKİDASYONLAR
# ============================================================
def ws_thread():
    if not HAS_WS:
        log('⚠️  websocket-client yok — canlı likidasyon takibi kapalı')
        return
    url = f'wss://fstream.binance.com/stream?streams={SYMBOL_LOWER}@forceOrder'

    def on_message(_ws, message):
        try:
            data = json.loads(message)
            d = data.get('data', {})
            if d.get('e') != 'forceOrder':
                return
            o = d.get('o', {})
            if str(o.get('s', '')).upper() != SYMBOL:
                return
            p = float(o.get('ap') or o.get('p') or 0)
            q = float(o.get('q') or 0)
            value = p * q
            if value < float(T('liq_big')):
                return
            side = str(o.get('S', '')).upper()
            pos_side = 'LONG' if side == 'SELL' else 'SHORT'
            emoji = '🔴' if pos_side == 'LONG' else '🟢'
            urgency = '🚨' if value >= 5000 else '⚡'
            tg_send(f'{urgency} <b>{COIN_NAME} LİKİDASYON</b>\n\n'
                    f'{emoji} <b>{pos_side}</b> pozisyon kapatıldı\n'
                    f'💰 Değer: <b>{fmt_usd(value)}</b>\n'
                    f'💵 Fiyat: <b>${fmt_price(p)}</b>\n'
                    f'⏰ {now_tr().strftime("%H:%M:%S")}')
            log(f'💥 Likidasyon: {pos_side} {fmt_usd(value)}')
            alert_count('liquidation')
        except Exception as e:
            log(f'WS mesaj hata: {e}')

    def on_error(_ws, err):
        log(f'WS hata: {err}')

    while True:
        try:
            log('🔌 Likidasyon WebSocket bağlanıyor...')
            ws = websocket.WebSocketApp(url, on_message=on_message, on_error=on_error)
            ws.run_forever(ping_interval=180, ping_timeout=20)
        except Exception as e:
            log(f'WS döngü hata: {e}')
        log('🔌 WS koptu, 20 saniye sonra tekrar denenecek')
        time.sleep(20)

# ============================================================
# RAPORLAR
# ============================================================
def fetch_trades_window(hours):
    """Belirtilen saat aralığındaki tüm aggTrade'leri sayfalı çeker."""
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(hours * 3600 * 1000)
    out = []
    cursor = start_ms
    guard = 0
    while cursor < end_ms and guard < 25:
        chunk = get_agg_trades(cursor, end_ms, 1000) or []
        if not chunk:
            break
        out.extend(chunk)
        if len(chunk) < 1000:
            break
        nxt = chunk[-1].get('T', cursor) + 1
        if nxt <= cursor:
            break
        cursor = nxt
        guard += 1
        time.sleep(0.12)
    return out

def summarize_trades(trades):
    big_buy = {'value': 0, 'price': 0, 'time': 0}
    big_sell = {'value': 0, 'price': 0, 'time': 0}
    bc = sc = 0
    bv = sv = 0.0
    for t in trades:
        try:
            p = float(t['p']); q = float(t['q'])
            v = p * q
            if t.get('m', False):
                sc += 1; sv += v
                if v > big_sell['value']:
                    big_sell = {'value': v, 'price': p, 'time': t.get('T', 0)}
            else:
                bc += 1; bv += v
                if v > big_buy['value']:
                    big_buy = {'value': v, 'price': p, 'time': t.get('T', 0)}
        except:
            continue
    return big_buy, big_sell, bc, sc, bv, sv

def ls_sentiment(ratio):
    if ratio > 1.5:
        return '🐂 Aşırı LONG'
    if ratio > 1.1:
        return '📈 LONG ağırlıklı'
    if ratio > 0.9:
        return '⚖️ Dengeli'
    if ratio > 0.66:
        return '📉 SHORT ağırlıklı'
    return '🐻 Aşırı SHORT'

def build_4h_report():
    log('📊 4 saatlik rapor hazırlanıyor...')
    klines = get_klines('5m', 48) or []
    if len(klines) < 10:
        return None
    open_price = float(klines[0][1])
    close_price = float(klines[-1][4])
    change = ((close_price - open_price) / open_price) * 100 if open_price else 0
    high = max(float(k[2]) for k in klines)
    low = min(float(k[3]) for k in klines)

    trades = fetch_trades_window(4)
    big_buy, big_sell, bc, sc, bv, sv = summarize_trades(trades)

    fund = get_funding() or {}
    try:
        frate = float(fund.get('lastFundingRate', 0)) * 100
    except:
        frate = 0.0
    try:
        nfund = int(fund.get('nextFundingTime', 0))
    except:
        nfund = 0

    ls = get_long_short()
    if ls:
        try:
            long_pct = float(ls.get('longAccount', 0)) * 100
            short_pct = float(ls.get('shortAccount', 0)) * 100
            lsr = float(ls.get('longShortRatio', 1))
        except:
            long_pct = short_pct = lsr = 0
    else:
        long_pct = short_pct = lsr = 0

    mc = get_market_cap()

    arrow = '📈' if change >= 0 else '📉'
    dot = '🟢' if change >= 0 else '🔴'

    m = f'{arrow} <b>{COIN_NAME} 4 SAATLİK RAPOR</b>\n'
    m += f'<i>{now_tr().strftime("%d.%m.%Y · %H:%M")}</i>\n'
    m += '━━━━━━━━━━━━━━━━━\n\n'

    m += '<b>📊 4 SAATLİK DEĞİŞİM</b>\n'
    m += f'{dot} <b>{change:+.2f}%</b>\n'
    m += f'📂 Başlangıç: <code>${fmt_price(open_price)}</code>\n'
    m += f'📁 Şimdi: <code>${fmt_price(close_price)}</code>\n'
    m += f'⬆️ En yüksek: <code>${fmt_price(high)}</code>\n'
    m += f'⬇️ En düşük: <code>${fmt_price(low)}</code>\n\n'

    m += '<b>🏆 EN BÜYÜK İŞLEMLER</b>\n'
    if big_buy['value'] > 0:
        t1 = dt.datetime.fromtimestamp(big_buy['time']/1000, TR_TZ).strftime('%H:%M')
        m += f'🟢 Alış: <b>{fmt_usd(big_buy["value"])}</b> @ ${fmt_price(big_buy["price"])} ({t1})\n'
    else:
        m += '🟢 Alış: <i>kayıt yok</i>\n'
    if big_sell['value'] > 0:
        t2 = dt.datetime.fromtimestamp(big_sell['time']/1000, TR_TZ).strftime('%H:%M')
        m += f'🔴 Satış: <b>{fmt_usd(big_sell["value"])}</b> @ ${fmt_price(big_sell["price"])} ({t2})\n'
    else:
        m += '🔴 Satış: <i>kayıt yok</i>\n'
    m += '\n'

    total = bc + sc
    bpct = (bc / total * 100) if total else 0
    spct = (sc / total * 100) if total else 0
    m += '<b>📋 İŞLEM SAYILARI</b>\n'
    m += f'🟢 Alış: <b>{bc:,}</b> ({bpct:.1f}%) · {fmt_usd(bv)}\n'
    m += f'🔴 Satış: <b>{sc:,}</b> ({spct:.1f}%) · {fmt_usd(sv)}\n'
    m += f'📦 Toplam: <b>{total:,}</b> işlem · {fmt_usd(bv+sv)}\n\n'

    # ---- FUNDING + FLIP ----
    m += '<b>💸 FUNDING RATE</b>\n'
    m += f'Oran: <b>{frate:+.4f}%</b>\n'
    if frate > 0:
        m += '➡️ <b>LONG\'lar SHORT\'lara ödüyor</b> 🔴\n'
    elif frate < 0:
        m += '➡️ <b>SHORT\'lar LONG\'lara ödüyor</b> 🟢\n'
    else:
        m += '➡️ Nötr\n'
    prev_f = STATE.get('last_funding_rate')
    if prev_f is not None:
        diff = frate - prev_f
        if (prev_f > 0 and frate < 0) or (prev_f < 0 and frate > 0):
            yon = 'SHORT ödüyor' if frate < 0 else 'LONG ödüyor'
            eski = 'LONG ödüyordu' if prev_f > 0 else 'SHORT ödüyordu'
            m += f'⚠️ <b>YÖN DEĞİŞTİ:</b> {eski} → {yon}\n'
        else:
            m += f'📊 Önceki rapor: {prev_f:+.4f}% ({diff:+.4f} değişim)\n'
    STATE['last_funding_rate'] = frate
    if nfund:
        m += f'⏳ Sonraki: <code>{dt.datetime.fromtimestamp(nfund/1000, TR_TZ).strftime("%H:%M")}</code>\n'
    m += '\n'

    # ---- LONG/SHORT + DEĞİŞİM ----
    m += '<b>⚖️ LONG / SHORT ORANI</b>\n'
    if ls:
        m += f'🟢 Long: <b>{long_pct:.1f}%</b>\n'
        m += f'🔴 Short: <b>{short_pct:.1f}%</b>\n'
        m += f'🎯 Oran: <code>{lsr:.3f}</code> — {ls_sentiment(lsr)}\n'
        prev_ls = STATE.get('last_ls_ratio')
        if prev_ls:
            d = lsr - prev_ls
            if (prev_ls < 1.0 <= lsr) or (prev_ls >= 1.0 > lsr):
                taraf = 'LONG tarafına' if lsr >= 1.0 else 'SHORT tarafına'
                m += f'⚠️ <b>DENGE DEĞİŞTİ:</b> {prev_ls:.3f} → {lsr:.3f} ({taraf} geçti)\n'
            else:
                nasil = 'long baskısı arttı' if d > 0 else 'long baskısı azaldı'
                m += f'📊 Önceki rapor: {prev_ls:.3f} → {lsr:.3f} ({nasil})\n'
        STATE['last_ls_ratio'] = lsr
        m += '\n'
    else:
        m += '<i>Veri alınamadı</i>\n\n'

    m += '<b>💼 MARKET CAP</b>\n'
    if mc and mc.get('mcap'):
        m += f'💵 MC: <b>{fmt_usd(mc["mcap"])}</b>'
        if mc.get('rank'):
            m += f' (#{mc["rank"]})'
        m += '\n'
        m += f'🔢 FDV: {fmt_usd(mc.get("fdv", 0))}\n'
        m += f'📊 Dolaşımdaki: {mc.get("supply_circ", 0):,.0f} {COIN_NAME}'
        if mc.get('source') == 'fallback':
            m += '\n<i>⚠️ Tahmini (CoinGecko erişilemedi)</i>'
        m += '\n'
    else:
        m += '<i>Veri alınamadı</i>\n'

    # ---- POZİSYON + LIQ ----
    pnl = calc_pnl(close_price)
    roe = calc_roe(close_price)
    ld = liq_distance_pct(close_price)
    m += '\n<b>💼 POZİSYON</b>\n'
    m += f'PnL: <b>{fmt_pnl(pnl)}</b> · ROE: <b>{roe:+.2f}%</b>\n'
    if ld is not None:
        shield = '🟢' if ld > 25 else '🟡' if ld > 15 else '🔴'
        m += f'{shield} Liq mesafesi: <b>{ld:.1f}%</b> (${fmt_price(CFG.get("liq_price"))})\n'

    return m

def build_daily_report():
    log('📅 Günlük rapor hazırlanıyor...')
    s = get_24h_stats() or {}
    try:
        open_price = float(s.get('openPrice', 0))
        close_price = float(s.get('lastPrice', 0))
        high = float(s.get('highPrice', 0))
        low = float(s.get('lowPrice', 0))
        volume = float(s.get('quoteVolume', 0))
        change = float(s.get('priceChangePercent', 0))
        count = int(s.get('count', 0))
    except:
        return None

    fund = get_funding() or {}
    try:
        frate = float(fund.get('lastFundingRate', 0)) * 100
    except:
        frate = 0.0

    ls = get_long_short()
    mc = get_market_cap()

    arrow = '📈' if change >= 0 else '📉'
    dot = '🟢' if change >= 0 else '🔴'

    m = f'📅 <b>{COIN_NAME} GÜNLÜK ÖZET</b>\n'
    m += f'<i>{now_tr().strftime("%d.%m.%Y")} kapanışı</i>\n'
    m += '━━━━━━━━━━━━━━━━━\n\n'
    m += f'<b>{arrow} 24 SAATLİK PERFORMANS</b>\n'
    m += f'{dot} <b>{change:+.2f}%</b>\n'
    m += f'📂 Açılış: <code>${fmt_price(open_price)}</code>\n'
    m += f'📁 Kapanış: <code>${fmt_price(close_price)}</code>\n'
    m += f'⬆️ Tepe: <code>${fmt_price(high)}</code>\n'
    m += f'⬇️ Dip: <code>${fmt_price(low)}</code>\n'
    m += f'📊 Hacim: <b>{fmt_usd(volume)}</b>\n'
    m += f'📋 Toplam işlem: <b>{count:,}</b>\n\n'

    m += '<b>💸 FUNDING RATE</b>\n'
    m += f'<b>{frate:+.4f}%</b> — '
    m += 'LONG\'lar ödüyor 🔴\n\n' if frate > 0 else ('SHORT\'lar ödüyor 🟢\n\n' if frate < 0 else 'Nötr\n\n')

    if ls:
        try:
            lp = float(ls.get('longAccount', 0)) * 100
            sp = float(ls.get('shortAccount', 0)) * 100
            lsr = float(ls.get('longShortRatio', 1))
            m += '<b>⚖️ LONG / SHORT</b>\n'
            m += f'🟢 Long: <b>{lp:.1f}%</b> · 🔴 Short: <b>{sp:.1f}%</b>\n'
            m += f'🎯 Oran: <code>{lsr:.3f}</code> — {ls_sentiment(lsr)}\n\n'
        except:
            pass

    if mc and mc.get('mcap'):
        m += '<b>💼 MARKET CAP</b>\n'
        m += f'💵 MC: <b>{fmt_usd(mc["mcap"])}</b>'
        if mc.get('rank'):
            m += f' (#{mc["rank"]})'
        m += '\n'
        m += f'📊 Dolaşımdaki: {mc.get("supply_circ", 0):,.0f} {COIN_NAME}\n'

    # Günün uyarı istatistiği
    ac = STATE.get('alert_counter', {})
    if ac:
        toplam = sum(ac.values())
        m += f'\n<b>🔔 BUGÜNKÜ UYARILAR</b>\n'
        m += f'Toplam <b>{toplam}</b> bildirim\n'
        parts = []
        names = {'drift': 'hareket', 'streak': 'seri', 'drawdown': 'geri çekilme',
                 'recovery': 'toparlanma', 'whale': 'balina', 'liquidation': 'likidasyon',
                 'alarm': 'alarm', 'liq_band': 'liq uyarısı', 'spike': 'spike',
                 'volume': 'hacim', 'gec': 'diğer'}
        for k, v in sorted(ac.items(), key=lambda kv: -kv[1]):
            parts.append(f'{names.get(k, k)}: {v}')
        m += '<i>' + ' · '.join(parts) + '</i>\n'
    STATE['alert_counter'] = {}

    if close_price > 0:
        pnl = calc_pnl(close_price)
        roe = calc_roe(close_price)
        ld = liq_distance_pct(close_price)
        target = float(CFG.get('pos_target', 0))
        m += '\n<b>💼 POZİSYON DURUMU</b>\n'
        m += f'💵 PnL: <b>{fmt_pnl(pnl)}</b>\n'
        m += f'📊 ROE: <b>{roe:+.2f}%</b>\n'
        if target > 0:
            m += f'🎯 Hedef: ${fmt_price(target)} ({((target-close_price)/close_price*100):+.1f}% uzakta)\n'
        if ld is not None:
            shield = '🟢' if ld > 25 else '🟡' if ld > 15 else '🔴'
            m += f'{shield} Liq mesafesi: <b>{ld:.1f}%</b>\n'

    m += '\n<i>İyi geceler 🌙</i>'
    return m

def build_weekly_report():
    log('📆 Haftalık rapor hazırlanıyor...')
    klines = get_klines('1h', 168) or []
    if len(klines) < 24:
        return None
    open_price = float(klines[0][1])
    close_price = float(klines[-1][4])
    change = ((close_price - open_price) / open_price) * 100 if open_price else 0
    high = max(float(k[2]) for k in klines)
    low = min(float(k[3]) for k in klines)
    total_vol = sum(float(k[7]) for k in klines)  # quote volume

    # Haftanın en büyük işlemleri (son 24 saatten örnekleme — API limiti)
    trades = fetch_trades_window(24)
    big_buy, big_sell, bc, sc, bv, sv = summarize_trades(trades)

    mc = get_market_cap()
    fund = get_funding() or {}
    try:
        frate = float(fund.get('lastFundingRate', 0)) * 100
    except:
        frate = 0.0

    arrow = '📈' if change >= 0 else '📉'
    dot = '🟢' if change >= 0 else '🔴'

    m = f'📆 <b>{COIN_NAME} HAFTALIK ÖZET</b>\n'
    m += f'<i>{now_tr().strftime("%d.%m.%Y")} · geçen 7 gün</i>\n'
    m += '━━━━━━━━━━━━━━━━━\n\n'
    m += f'<b>{arrow} 7 GÜNLÜK PERFORMANS</b>\n'
    m += f'{dot} <b>{change:+.2f}%</b>\n'
    m += f'📂 Hafta başı: <code>${fmt_price(open_price)}</code>\n'
    m += f'📁 Şimdi: <code>${fmt_price(close_price)}</code>\n'
    m += f'⬆️ Hafta tepesi: <code>${fmt_price(high)}</code>\n'
    m += f'⬇️ Hafta dibi: <code>${fmt_price(low)}</code>\n'
    if low > 0:
        m += f'📐 Oynaklık aralığı: <b>{((high-low)/low*100):.1f}%</b>\n'
    m += f'📊 7 günlük hacim: <b>{fmt_usd(total_vol)}</b>\n\n'

    m += '<b>🏆 SON 24 SAATİN EN BÜYÜKLERİ</b>\n'
    if big_buy['value'] > 0:
        m += f'🟢 Alış: <b>{fmt_usd(big_buy["value"])}</b> @ ${fmt_price(big_buy["price"])}\n'
    if big_sell['value'] > 0:
        m += f'🔴 Satış: <b>{fmt_usd(big_sell["value"])}</b> @ ${fmt_price(big_sell["price"])}\n'
    m += '\n'

    m += '<b>💸 FUNDING</b>\n'
    m += f'Anlık oran: <b>{frate:+.4f}%</b> — '
    m += 'LONG ödüyor 🔴\n\n' if frate > 0 else ('SHORT ödüyor 🟢\n\n' if frate < 0 else 'Nötr\n\n')

    if mc and mc.get('mcap'):
        m += '<b>💼 MARKET CAP</b>\n'
        m += f'💵 <b>{fmt_usd(mc["mcap"])}</b>'
        if mc.get('rank'):
            m += f' (#{mc["rank"]})'
        m += '\n\n'

    pnl = calc_pnl(close_price)
    roe = calc_roe(close_price)
    ld = liq_distance_pct(close_price)
    wk_start = STATE.get('week_start_pnl')
    m += '<b>💼 POZİSYON</b>\n'
    m += f'💵 PnL: <b>{fmt_pnl(pnl)}</b> · ROE: <b>{roe:+.2f}%</b>\n'
    if wk_start is not None:
        diff = pnl - wk_start
        yon = '📈' if diff >= 0 else '📉'
        m += f'{yon} Haftalık PnL değişimi: <b>{fmt_pnl(diff)}</b>\n'
    if ld is not None:
        shield = '🟢' if ld > 25 else '🟡' if ld > 15 else '🔴'
        m += f'{shield} Liq mesafesi: <b>{ld:.1f}%</b>\n'
    STATE['week_start_pnl'] = pnl

    m += '\n<i>Yeni hafta hayırlı olsun 🚀</i>'
    return m

# ============================================================
# TELEGRAM KOMUTLARI
# ============================================================
HELP_TEXT_TMPL = """📖 <b>{coin} BOT KOMUTLARI</b>
━━━━━━━━━━━━━━━━━

<b>📊 DURUM</b>
<code>/durum</code> — Anlık fiyat, PnL, ROE, liq mesafesi
<code>/liq</code> — Likidasyon detayı ve bant durumu
<code>/rapor</code> — 4 saatlik raporu şimdi üret
<code>/hafta</code> — Haftalık özeti şimdi üret

<b>🔔 ALARMLAR</b>
<code>/alarm 0.25</code> — Fiyat yukarı alarmı
<code>/alarm -0.15</code> — Fiyat aşağı alarmı
<code>/alarmlar</code> — Alarm listesi (numaralı)
<code>/sil 2</code> — 2 numaralı alarmı sil

<b>⚙️ AYARLAR</b>
<code>/liqfiyat 0.1150</code> — Liq güncelle (bantlar otomatik)
<code>/liqbant 0.15 0.143 0.137</code> — Bantları elle ayarla
<code>/pozisyon 0.1663 39120 2840.67 0.1210</code> — Entry/adet/margin/liq (hepsi tek seferde)
<code>/hedef 0.40</code> — Hedef fiyatı güncelle
<code>/esik drift_1h 4</code> — Eşik değeri değiştir
<code>/esikler</code> — Tüm eşikleri listele

<code>/bilgi</code> — Bu menü"""

def cmd_durum():
    price = get_price()
    if not price:
        return '⚠️ Fiyat alınamadı, tekrar dene.'
    pnl = calc_pnl(price)
    roe = calc_roe(price)
    ld = liq_distance_pct(price)
    s = get_24h_stats() or {}
    try:
        ch24 = float(s.get('priceChangePercent', 0))
    except:
        ch24 = 0
    kl = get_klines('5m', 12) or []
    ch1h = 0
    if len(kl) >= 12:
        o = float(kl[0][1])
        if o:
            ch1h = ((price - o) / o) * 100

    dot24 = '🟢' if ch24 >= 0 else '🔴'
    dot1h = '🟢' if ch1h >= 0 else '🔴'
    m = f'📊 <b>{COIN_NAME} DURUM</b>\n'
    m += f'<i>{now_tr().strftime("%d.%m.%Y · %H:%M:%S")}</i>\n'
    m += '━━━━━━━━━━━━━━━━━\n\n'
    m += f'💵 Fiyat: <b>${fmt_price(price)}</b>\n'
    m += f'{dot1h} 1 saat: <b>{ch1h:+.2f}%</b>\n'
    m += f'{dot24} 24 saat: <b>{ch24:+.2f}%</b>\n\n'
    m += f'💰 PnL: <b>{fmt_pnl(pnl)}</b>\n'
    m += f'📊 ROE: <b>{roe:+.2f}%</b>\n'
    m += f'📦 Pozisyon: {fmt_usd(float(CFG.get("pos_qty",0)) * price)}\n\n'
    if ld is not None:
        shield = '🟢' if ld > 25 else '🟡' if ld > 15 else '🔴'
        m += f'{shield} Liq mesafesi: <b>{ld:.1f}%</b> (${fmt_price(CFG.get("liq_price"))})\n'
    target = float(CFG.get('pos_target', 0))
    if target > 0:
        m += f'🎯 Hedef: ${fmt_price(target)} ({((target-price)/price*100):+.1f}% uzakta)\n'
    alarms = CFG.get('alarms') or []
    m += f'\n🔔 Aktif alarm: <b>{len(alarms)}</b>'
    return m

def cmd_liq():
    price = get_price()
    if not price:
        return '⚠️ Fiyat alınamadı.'
    liq = float(CFG.get('liq_price', 0))
    bands = sorted([float(b) for b in (CFG.get('liq_bands') or DEFAULT_LIQ_BANDS)], reverse=True)
    ld = liq_distance_pct(price)
    labels = ['🟡 Bilgi', '🟠 Dikkat', '🔴 Acil']

    m = '🛡 <b>LİKİDASYON DURUMU</b>\n'
    m += '━━━━━━━━━━━━━━━━━\n\n'
    m += f'💵 Anlık fiyat: <b>${fmt_price(price)}</b>\n'
    m += f'☠️ Liq fiyatı: <b>${fmt_price(liq)}</b>\n'
    if ld is not None:
        shield = '🟢' if ld > 25 else '🟡' if ld > 15 else '🔴'
        m += f'{shield} Mesafe: <b>{ld:.1f}%</b>\n'
        drop = price - liq
        m += f'📏 Düşme payı: <b>${fmt_price(drop)}</b>\n'
    m += '\n<b>UYARI BANTLARI</b>\n'
    fired = STATE.get('liq_band_fired', {})
    for i, b in enumerate(bands):
        lbl = labels[i] if i < len(labels) else '⚠️ Uyarı'
        if price <= b:
            durum = '⛔ İÇİNDE'
        else:
            uzaklik = ((price - b) / price) * 100
            durum = f'✅ {uzaklik:.1f}% üstünde'
        m += f'{lbl}: <code>${fmt_price(b)}</code> — {durum}\n'
    return m

def cmd_alarm(args):
    if not args:
        return '⚠️ Kullanım: <code>/alarm 0.25</code> (yukarı) veya <code>/alarm -0.15</code> (aşağı)'
    try:
        val = float(args[0].replace(',', '.'))
    except:
        return '⚠️ Geçersiz sayı. Örnek: <code>/alarm 0.25</code>'
    if val == 0:
        return '⚠️ Sıfır olamaz.'
    atype = 'down' if val < 0 else 'up'
    target = abs(val)
    alarms = CFG.get('alarms') or []
    for a in alarms:
        if a.get('type') == atype and abs(float(a.get('target', 0)) - target) < 1e-9:
            return f'ℹ️ Bu alarm zaten var: {atype} {fmt_price(target)}'
    alarms.append({'type': atype, 'target': target})
    CFG['alarms'] = alarms
    save_config(CFG)
    # Tetiklenmiş listesinden temizle (yeniden kurulabilsin)
    key = f'{atype}:{target}'
    STATE['fired_alarms'] = [k for k in STATE.get('fired_alarms', []) if k != key]
    yon = 'aşağı düşerse' if atype == 'down' else 'yukarı geçerse'
    price = get_price()
    extra = ''
    if price:
        extra = f'\n💵 Anlık fiyat: ${fmt_price(price)}'
    return (f'✅ <b>Alarm kuruldu</b>\n\n'
            f'🎯 Fiyat <b>${fmt_price(target)}</b> seviyesini <b>{yon}</b> haber vereceğim.'
            f'{extra}\n\n📋 Toplam alarm: <b>{len(alarms)}</b>')

def cmd_alarmlar():
    alarms = CFG.get('alarms') or []
    if not alarms:
        return '📭 Kayıtlı alarm yok.\n\nEklemek için: <code>/alarm 0.25</code>'
    fired = set(STATE.get('fired_alarms', []))
    price = get_price()
    m = '🔔 <b>ALARM LİSTESİ</b>\n━━━━━━━━━━━━━━━━━\n\n'
    for i, a in enumerate(alarms, 1):
        atype = a.get('type')
        target = float(a.get('target', 0))
        key = f'{atype}:{target}'
        if atype == 'pnl':
            desc = f'PnL {"+" if target>=0 else "-"}${abs(target):.2f}'
            icon = '💰'
        else:
            icon = '📈' if atype == 'up' else '📉'
            desc = f'${fmt_price(target)} {"üstü" if atype=="up" else "altı"}'
        durum = ' <i>(tetiklendi)</i>' if key in fired else ''
        mesafe = ''
        if price and atype in ('up', 'down'):
            d = ((target - price) / price) * 100
            mesafe = f' · {d:+.1f}%'
        m += f'<b>{i}.</b> {icon} {desc}{mesafe}{durum}\n'
    m += f'\n🗑 Silmek için: <code>/sil 1</code>'
    if price:
        m += f'\n💵 Anlık: ${fmt_price(price)}'
    return m

def cmd_sil(args):
    if not args:
        return '⚠️ Kullanım: <code>/sil 2</code>\n\nNumaraları görmek için: <code>/alarmlar</code>'
    try:
        idx = int(args[0])
    except:
        return '⚠️ Geçersiz numara.'
    alarms = CFG.get('alarms') or []
    if idx < 1 or idx > len(alarms):
        return f'⚠️ 1 ile {len(alarms)} arasında bir numara ver.'
    removed = alarms.pop(idx - 1)
    CFG['alarms'] = alarms
    save_config(CFG)
    key = f'{removed.get("type")}:{float(removed.get("target",0))}'
    STATE['fired_alarms'] = [k for k in STATE.get('fired_alarms', []) if k != key]
    return (f'🗑 <b>Alarm silindi</b>\n\n'
            f'{removed.get("type")} · ${fmt_price(removed.get("target"))}\n\n'
            f'📋 Kalan alarm: <b>{len(alarms)}</b>')


# ============================================================
# OTOMATİK LİQ BANTLARI
# Bantlar, anlık fiyat ile liq arasındaki mesafenin
# %60 (bilgi), %40 (dikkat), %22 (acil) noktalarına kurulur.
# ============================================================
AUTO_BAND_FRACS = (0.60, 0.40, 0.22)

def auto_liq_bands(liq, price):
    """Liq ve anlık fiyattan 3 uyarı bandı üretir. Fiyat liq'in üstünde değilse None."""
    try:
        liq = float(liq); price = float(price)
    except:
        return None
    if liq <= 0 or price <= liq:
        return None
    gap = price - liq
    return [round(liq + gap * f, PRICE_DEC) for f in AUTO_BAND_FRACS]

def apply_auto_bands(liq):
    """Bantları hesaplayıp kaydeder, tetiklenmiş bant hafızasını sıfırlar. Mesaj satırları döner."""
    price = get_price()
    bands = auto_liq_bands(liq, price) if price else None
    if not bands:
        return ''
    CFG['liq_bands'] = bands
    save_config(CFG)
    STATE['liq_band_fired'] = {}
    labels = ['🟡 Bilgi', '🟠 Dikkat', '🔴 Acil']
    m = '\n\n🛡 <b>Uyarı bantları otomatik ayarlandı</b>\n'
    for i, b in enumerate(bands):
        m += f'{labels[i]}: <code>${fmt_price(b)}</code>\n'
    m += '<i>Elle ayarlamak istersen: /liqbant</i>'
    return m

def cmd_liqfiyat(args):
    if not args:
        return (f'⚠️ Kullanım: <code>/liqfiyat 0.1150</code>\n\n'
                f'Mevcut: <b>${fmt_price(CFG.get("liq_price"))}</b>')
    try:
        val = float(args[0].replace(',', '.'))
    except:
        return '⚠️ Geçersiz sayı.'
    if val <= 0:
        return '⚠️ Pozitif olmalı.'
    old = CFG.get('liq_price')
    CFG['liq_price'] = val
    save_config(CFG)
    STATE['liq_band_fired'] = {}
    price = get_price()
    m = f'✅ <b>Liq fiyatı güncellendi</b>\n\n'
    m += f'Eski: ${fmt_price(old)}\nYeni: <b>${fmt_price(val)}</b>\n'
    if price:
        d = ((price - val) / price) * 100
        m += f'\n💵 Anlık: ${fmt_price(price)}\n📏 Mesafe: <b>{d:.1f}%</b>'
    m += apply_auto_bands(val)
    return m

def cmd_liqbant(args):
    if len(args) < 1:
        cur = CFG.get('liq_bands') or DEFAULT_LIQ_BANDS
        return ('⚠️ Kullanım: <code>/liqbant 0.15 0.143 0.137</code>\n\n'
                f'Mevcut: {", ".join("$"+fmt_price(b) for b in cur)}')
    try:
        vals = [float(a.replace(',', '.')) for a in args]
    except:
        return '⚠️ Geçersiz sayı(lar).'
    vals = sorted(vals, reverse=True)
    CFG['liq_bands'] = vals
    save_config(CFG)
    STATE['liq_band_fired'] = {}
    labels = ['🟡 Bilgi', '🟠 Dikkat', '🔴 Acil']
    m = '✅ <b>Uyarı bantları güncellendi</b>\n\n'
    for i, v in enumerate(vals):
        lbl = labels[i] if i < len(labels) else '⚠️ Uyarı'
        m += f'{lbl}: <code>${fmt_price(v)}</code>\n'
    return m

def cmd_pozisyon(args):
    if len(args) < 3:
        return ('⚠️ Kullanım: <code>/pozisyon ENTRY ADET MARGIN [LİQ]</code>\n'
                'Örnek: <code>/pozisyon 0.1663 39120 2840.67 0.1210</code>\n'
                '<i>Liq yazarsan uyarı bantları da otomatik ayarlanır.</i>\n\n'
                f'Mevcut:\nEntry: {fmt_price(CFG.get("pos_entry"))}\n'
                f'Adet: {float(CFG.get("pos_qty",0)):,.0f}\n'
                f'Margin: ${float(CFG.get("pos_margin",0)):.2f}')
    try:
        entry = float(args[0].replace(',', '.'))
        qty = float(args[1].replace(',', '.'))
        margin = float(args[2].replace(',', '.'))
        new_liq = float(args[3].replace(',', '.')) if len(args) >= 4 else None
    except:
        return '⚠️ Geçersiz sayı(lar).'
    if new_liq is not None and new_liq <= 0:
        return '⚠️ Liq pozitif olmalı.'
    CFG['pos_entry'] = entry
    CFG['pos_qty'] = qty
    CFG['pos_margin'] = margin
    save_config(CFG)
    price = get_price()
    m = '✅ <b>Pozisyon güncellendi</b>\n\n'
    m += f'📍 Entry: <b>${fmt_price(entry)}</b>\n'
    m += f'📦 Adet: <b>{qty:,.0f}</b> {COIN_NAME}\n'
    m += f'💵 Margin: <b>${margin:.2f}</b>\n'
    if price:
        m += f'\n💰 Yeni PnL: <b>{fmt_pnl(calc_pnl(price))}</b>\n'
        m += f'📊 Yeni ROE: <b>{calc_roe(price):+.2f}%</b>'
    if new_liq is not None:
        CFG['liq_price'] = new_liq
        save_config(CFG)
        STATE['liq_band_fired'] = {}
        m += f'\n☠️ Liq: <b>${fmt_price(new_liq)}</b>'
        m += apply_auto_bands(new_liq)
    else:
        m += '\n\n⚠️ Liq fiyatın da değiştiyse: <code>/liqfiyat YENİ</code>'
    return m

def cmd_hedef(args):
    if not args:
        cur = float(CFG.get('pos_target', 0))
        price = get_price()
        m = f'⚠️ Kullanım: <code>/hedef 0.40</code>\n\nMevcut hedef: <b>${fmt_price(cur)}</b>'
        if price and cur > 0:
            m += f'\n💵 Anlık: ${fmt_price(price)}\n📏 Uzaklık: <b>{((cur-price)/price*100):+.1f}%</b>'
        return m
    try:
        val = float(args[0].replace(',', '.'))
    except:
        return '⚠️ Geçersiz sayı.'
    if val <= 0:
        return '⚠️ Pozitif olmalı.'
    old = CFG.get('pos_target')
    CFG['pos_target'] = val
    save_config(CFG)
    price = get_price()
    m = f'🎯 <b>Hedef güncellendi</b>\n\nEski: ${fmt_price(old)}\nYeni: <b>${fmt_price(val)}</b>'
    if price:
        pnl_at_target = (val - float(CFG.get('pos_entry', 0))) * float(CFG.get('pos_qty', 0))
        m += f'\n\n💵 Anlık: ${fmt_price(price)}'
        m += f'\n📏 Uzaklık: <b>{((val-price)/price*100):+.1f}%</b>'
        m += f'\n💰 Hedefte PnL: <b>{fmt_pnl(pnl_at_target)}</b>'
    return m

def cmd_esik(args):
    th = CFG.setdefault('thresholds', dict(DEFAULT_THRESHOLDS))
    if len(args) < 2:
        return ('⚠️ Kullanım: <code>/esik drift_1h 4</code>\n\n'
                'Listeyi görmek için: <code>/esikler</code>')
    key = args[0]
    if key not in DEFAULT_THRESHOLDS:
        return f'⚠️ Bilinmeyen eşik: <code>{key}</code>\n\n<code>/esikler</code> ile listeye bak.'
    try:
        val = float(args[1].replace(',', '.'))
    except:
        return '⚠️ Geçersiz sayı.'
    old = th.get(key)
    th[key] = val
    save_config(CFG)
    return f'✅ <b>{key}</b>: {old} → <b>{val}</b>'

def cmd_esikler():
    th = CFG.get('thresholds', DEFAULT_THRESHOLDS)
    aciklama = {
        'drift_30m': '30 dk toplam değişim eşiği (%)',
        'drift_1h': '1 saat toplam değişim eşiği (%)',
        'drift_4h': '4 saat toplam değişim eşiği (%)',
        'streak_candles': 'Ardışık mum sayısı',
        'streak_min_move': 'Seri için min. toplam hareket (%)',
        'drawdown_levels': 'Geri çekilme kademeleri (%)',
        'whale_huge': 'Süper balina eşiği ($)',
        'liq_big': 'Likidasyon bildirim eşiği ($)',
        'price_spike': 'Ani 5dk hareket eşiği (%)',
        'volume_spike_x': 'Hacim spike katsayısı (x)',
    }
    m = '⚙️ <b>EŞİK DEĞERLERİ</b>\n━━━━━━━━━━━━━━━━━\n\n'
    for k in DEFAULT_THRESHOLDS:
        v = th.get(k, DEFAULT_THRESHOLDS[k])
        m += f'<code>{k}</code> = <b>{v}</b>\n<i>{aciklama.get(k,"")}</i>\n\n'
    m += 'Değiştirmek için: <code>/esik drift_1h 4</code>'
    return m

def handle_command(text):
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().lstrip('/')
    if '@' in cmd:
        cmd = cmd.split('@')[0]
    args = parts[1:]

    if cmd in ('bilgi', 'yardim', 'yardım', 'help', 'start', 'komutlar'):
        return HELP_TEXT_TMPL.format(coin=COIN_NAME)
    if cmd == 'durum':
        return cmd_durum()
    if cmd == 'liq':
        return cmd_liq()
    if cmd == 'rapor':
        tg_send('⏳ 4 saatlik rapor hazırlanıyor, biraz sürebilir...')
        r = build_4h_report()
        return r or '⚠️ Rapor oluşturulamadı.'
    if cmd == 'hafta':
        tg_send('⏳ Haftalık özet hazırlanıyor...')
        r = build_weekly_report()
        return r or '⚠️ Rapor oluşturulamadı.'
    if cmd == 'gunluk' or cmd == 'günlük':
        tg_send('⏳ Günlük özet hazırlanıyor...')
        r = build_daily_report()
        return r or '⚠️ Rapor oluşturulamadı.'
    if cmd == 'alarm':
        return cmd_alarm(args)
    if cmd in ('alarmlar', 'liste'):
        return cmd_alarmlar()
    if cmd == 'sil':
        return cmd_sil(args)
    if cmd == 'liqfiyat':
        return cmd_liqfiyat(args)
    if cmd == 'liqbant':
        return cmd_liqbant(args)
    if cmd == 'pozisyon':
        return cmd_pozisyon(args)
    if cmd in ('hedef', 'target'):
        return cmd_hedef(args)
    if cmd == 'esik' or cmd == 'eşik':
        return cmd_esik(args)
    if cmd in ('esikler', 'eşikler'):
        return cmd_esikler()
    return f'❓ Bilinmeyen komut: <code>/{cmd}</code>\n\n<code>/bilgi</code> ile komutları gör.'

def tg_poll_thread():
    """Telegram komutlarını dinler."""
    log('💬 Telegram komut dinleyici başladı')
    my_chat = str(CFG.get('tg_chat', ''))
    while True:
        try:
            offset = STATE.get('tg_offset', 0)
            updates = tg_get_updates(offset, timeout=25)
            for u in updates:
                STATE['tg_offset'] = u.get('update_id', 0) + 1
                msg = u.get('message') or u.get('edited_message') or {}
                chat_id = str((msg.get('chat') or {}).get('id', ''))
                text = msg.get('text', '')
                if not text:
                    continue
                # Sadece yetkili sohbete cevap ver
                if my_chat and chat_id != my_chat:
                    log(f'⛔ Yetkisiz sohbet: {chat_id}')
                    continue
                if not text.startswith('/'):
                    continue
                log(f'💬 Komut: {text}')
                try:
                    reply = handle_command(text)
                    if reply:
                        tg_send(reply)
                except Exception as e:
                    log(f'Komut hata: {e}')
                    tg_send(f'⚠️ Komut işlenirken hata: {str(e)[:100]}')
                save_state(STATE)
        except Exception as e:
            log(f'TG poll hata: {e}')
            time.sleep(5)

# ============================================================
# ZAMANLAMA
# ============================================================
REPORT_HOURS = [7, 11, 15, 19, 23]

def check_scheduled():
    n = now_tr()

    # 4 saatlik rapor
    if n.hour in REPORT_HOURS:
        tag = n.strftime('%Y-%m-%d_%H')
        if STATE.get('last_4h_report') != tag:
            r = build_4h_report()
            if r and tg_send(r):
                STATE['last_4h_report'] = tag
                log('✅ 4 saatlik rapor gönderildi')

    # Günlük özet 00:00
    if n.hour == 0:
        tag = n.strftime('%Y-%m-%d')
        if STATE.get('last_daily_report') != tag:
            r = build_daily_report()
            if r and tg_send(r):
                STATE['last_daily_report'] = tag
                log('✅ Günlük rapor gönderildi')

    # Haftalık özet — Pazartesi 03:00
    if n.weekday() == 0 and n.hour == 3:
        tag = n.strftime('%Y-W%W')
        if STATE.get('last_weekly_report') != tag:
            r = build_weekly_report()
            if r and tg_send(r):
                STATE['last_weekly_report'] = tag
                log('✅ Haftalık rapor gönderildi')

# ============================================================
# ANA DÖNGÜ
# ============================================================
def main_loop():
    log('🔄 Ana döngü başladı')
    last_whale_check = 0
    last_save = 0
    last_kline_check = 0
    tick = 0

    while True:
        try:
            tick += 1
            now = time.time()

            price = get_price()
            if price:
                check_alarms(price)
                check_liq_bands(price)

            # Hareket analizi — 60 saniyede bir
            if now - last_kline_check > 60:
                last_kline_check = now
                klines = get_klines('5m', 48)
                if klines:
                    signals = analyze_movement(klines)
                    if signals and price:
                        send_movement_alert(signals, price)

            # Balina kontrolü (REST yedek) — 3 dakikada bir
            if now - last_whale_check > 180:
                last_whale_check = now
                try:
                    check_whales_rest()
                except Exception as e:
                    log(f'Balina kontrol hata: {e}')

            # Zamanlanmış raporlar
            try:
                check_scheduled()
            except Exception as e:
                log(f'Rapor kontrol hata: {e}')

            # State kaydet — 60 saniyede bir
            if now - last_save > 60:
                last_save = now
                save_state(STATE)

            if tick % 60 == 0:
                p = f'${fmt_price(price)}' if price else '?'
                log(f'💓 Çalışıyor · fiyat {p} · tick {tick}')

        except Exception as e:
            log(f'Ana döngü hata: {e}')

        time.sleep(10)

# ============================================================
# SYSTEMD KURULUMU
# ============================================================
SERVICE_TEMPLATE = """[Unit]
Description={coin} Telegram Monitor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory={workdir}
ExecStart={python} {script}
Restart=always
RestartSec=15
StandardOutput=journal
StandardError=journal
MemoryMax=400M

[Install]
WantedBy=multi-user.target
"""

def do_install():
    import subprocess
    print('=' * 55)
    print(f'  {COIN_NAME} MONITOR — SERVİS KURULUMU')
    print('=' * 55)

    if os.geteuid() != 0:
        print('❌ root olarak çalıştırman lazım.')
        sys.exit(1)

    # websocket-client kontrolü
    if not HAS_WS:
        print('\n📦 websocket-client kuruluyor...')
        subprocess.run([sys.executable, '-m', 'pip', 'install',
                        'websocket-client', '--break-system-packages', '-q'])
        print('   ✅ tamam')

    content = SERVICE_TEMPLATE.format(
        coin=COIN_NAME,
        workdir=str(SCRIPT_DIR),
        python=sys.executable,
        script=str(SCRIPT_PATH))

    print(f'\n📝 Servis dosyası yazılıyor: {SERVICE_FILE}')
    with open(SERVICE_FILE, 'w') as f:
        f.write(content)
    print('   ✅ tamam')

    print('\n🔄 systemd yeniden yükleniyor...')
    subprocess.run(['systemctl', 'daemon-reload'])
    print('   ✅ tamam')

    print(f'\n⚙️  Servis etkinleştiriliyor (açılışta otomatik başlar)...')
    subprocess.run(['systemctl', 'enable', SERVICE_NAME], capture_output=True)
    print('   ✅ tamam')

    print('\n🛑 Eski cron kaydı kaldırılıyor...')
    try:
        cur = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
        mydir = str(SCRIPT_DIR)
        if cur.returncode == 0 and mydir in cur.stdout:
            # SADECE bu klasöre ait satırı sil — başka coin'in cron'una dokunma
            lines = [l for l in cur.stdout.splitlines() if mydir not in l]
            new_cron = '\n'.join(lines).strip() + '\n'
            p = subprocess.Popen(['crontab', '-'], stdin=subprocess.PIPE, text=True)
            p.communicate(new_cron)
            print('   ✅ cron satırı kaldırıldı')
        else:
            print('   ℹ️  cron kaydı bulunamadı, atlandı')
    except Exception as e:
        print(f'   ⚠️  cron temizlenemedi: {e}')

    print(f'\n🚀 Servis başlatılıyor...')
    subprocess.run(['systemctl', 'restart', SERVICE_NAME])
    time.sleep(4)

    r = subprocess.run(['systemctl', 'is-active', SERVICE_NAME],
                       capture_output=True, text=True)
    status = r.stdout.strip()

    print('\n' + '=' * 55)
    if status == 'active':
        print('  ✅ KURULUM TAMAM — SERVİS ÇALIŞIYOR')
    else:
        print(f'  ⚠️  SERVİS DURUMU: {status}')
    print('=' * 55)
    print(f"""
FAYDALI KOMUTLAR:

  Durum        : systemctl status {SERVICE_NAME}
  Canlı log    : journalctl -u {SERVICE_NAME} -f
  Son 50 satır : journalctl -u {SERVICE_NAME} -n 50
  Yeniden başlat: systemctl restart {SERVICE_NAME}
  Durdur       : systemctl stop {SERVICE_NAME}
  Başlat       : systemctl start {SERVICE_NAME}

Telegram'da  /bilgi  yaz, komutları gör.
""")
    if status == 'active':
        tg_send(f'✅ <b>{COIN_NAME} Monitor aktif</b>\n\n'
                f'📊 Sembol: <code>{SYMBOL}</code>\n'
                f'⚙️ Servis: <code>{SERVICE_NAME}</code>\n\n'
                'Sürekli servis olarak çalışıyor.\n\n'
                '<b>Takip edilenler:</b>\n'
                '• Yavaş fiyat hareketi (30dk / 1s / 4s)\n'
                '• Likidasyon yakınlık uyarıları\n'
                '• Canlı likidasyon takibi\n'
                '• Süper balina işlemleri\n'
                '• 4 saatlik + günlük + haftalık rapor\n\n'
                '<code>/bilgi</code> yaz, komutlara bak.')

def do_test():
    print('=' * 55)
    print(f'  {COIN_NAME} ({SYMBOL}) TEST ÇALIŞTIRMASI')
    print('=' * 55)
    price = get_price()
    print(f'\n💵 Fiyat: {price}')
    if not price:
        print('❌ Binance erişimi yok!')
        return
    print(f'💰 PnL: {calc_pnl(price):+.2f}')
    print(f'📊 ROE: {calc_roe(price):+.2f}%')
    ld = liq_distance_pct(price)
    print(f'🛡 Liq mesafesi: {ld:.1f}%' if ld else '🛡 Liq: -')
    print(f'\n📡 WebSocket modülü: {"✅ var" if HAS_WS else "❌ yok"}')
    print('\n📤 Telegram test mesajı gönderiliyor...')
    test_msg = (f'🧪 <b>{COIN_NAME} Test</b>\n\n'
                f'Fiyat: ${fmt_price(price)}\n'
                f'PnL: {fmt_pnl(calc_pnl(price))}\n')
    if ld is not None:
        test_msg += f'Liq mesafesi: {ld:.1f}%'
    ok = tg_send(test_msg)
    print('   ✅ gönderildi' if ok else '   ❌ başarısız')
    print('\n📊 Hareket analizi test ediliyor...')
    kl = get_klines('5m', 48)
    if kl:
        sig = analyze_movement(kl)
        print(f'   {len(sig)} sinyal bulundu')
        for s in sig:
            print(f'   • [{s["kind"]}] {s["text"][:70]}')
    print('\n✅ Test bitti')

# ============================================================
# GİRİŞ
# ============================================================
def main():
    global CFG, STATE

    if '--install' in sys.argv:
        CFG = load_config()
        do_install()
        return

    CFG = load_config()
    STATE = load_state()

    if '--test' in sys.argv:
        do_test()
        return

    log('=' * 50)
    log(f'🚀 {COIN_NAME} Monitor v4 — Sürekli Servis')
    log(f'   Sembol: {SYMBOL}  ·  CoinGecko: {COINGECKO_ID}')
    log(f'   Servis adı: {SERVICE_NAME}')
    log(f'   Klasör: {SCRIPT_DIR}')
    log(f'   Fiyat kaynağı: Binance Futures')
    log(f'   Liq fiyatı: ${fmt_price(CFG.get("liq_price"))}')
    log(f'   Uyarı bantları: {CFG.get("liq_bands")}')
    log(f'   Aktif alarm: {len(CFG.get("alarms") or [])}')
    log(f'   WebSocket: {"aktif" if HAS_WS else "KAPALI (websocket-client yok)"}')
    log('=' * 50)

    if not CFG.get('tg_token') or 'BURAYA' in str(CFG.get('tg_token')):
        log('❌ config.json içinde Telegram ayarı yok')
        sys.exit(1)

    # İş parçacıkları
    threading.Thread(target=tg_poll_thread, daemon=True).start()
    if HAS_WS:
        threading.Thread(target=ws_thread, daemon=True).start()

    try:
        main_loop()
    except KeyboardInterrupt:
        log('⏹  Durduruluyor...')
        save_state(STATE)

if __name__ == '__main__':
    main()
