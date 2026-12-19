import os
import time
import ccxt
import pandas as pd
import numpy as np
import requests
from datetime import datetime, timezone
import warnings

warnings.filterwarnings("ignore")

# ==============================================================================
# 1. FINAL KRİPTO BOT AYARLARI (2 YILLIK BACKTESTLE KİLİTLENEN KURALLAR)
# ==============================================================================
TELEGRAM_TOKEN    = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID  = os.environ.get("TELEGRAM_CHAT_ID")

KASA_USD          = 10000.0   # Fon hesabı bakiyesi ($)
RISK_ORANI        = 0.005     # %0.5 risk ($50)
MIN_PUAN          = 80        # Minimum kurulum puanı
MIN_RR            = 1.5       # Likidite yolu açık mı kontrolü (en az 1:1.5)
MAX_RR            = 5.0
TP1_RR            = 1.25      # %50 Kısmi Kâr + Stop Girişe (BE)
TP2_RR            = 2.50      # Kalan %50 Ana Hedef
STOP_PAYI         = 0.0020    # Swing dışına %0.20 fitil payı
MIN_STOP_PCT      = 0.0060    # Min stop (%0.60)
MAX_STOP_PCT      = 0.0400    # Max stop (%4.0)
YAKLASMA_PAYI     = 0.015
SADECE_M15_ONAYLI = True      # Sadece kapanmış M15 gövde onayıyla sinyal at

# --- RÖNTGEN FİLTRELERİ ---
MAX_BOLGE_YASI    = 29        # Eski Mıknatıs (30+ mum) YASAK
MAX_UTC_SAAT      = 17        # 17:00-24:00 UTC Akşam Ölü Seansı YASAK
MAX_EMA50_UZAK    = 20.0      # EMA50'den %20+ aşırı uzaklaşma YASAK

PARITELER = {
    "ETHUSD":  "ETH/USD",
    "AVAXUSD": "AVAX/USD",
    "SOLUSD":  "SOL/USD",
    "XRPUSD":  "XRP/USD",
}

bitstamp = ccxt.bitstamp()

def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID eksik!")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for deneme in range(3):
        try:
            r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": mesaj, "parse_mode": "HTML"}, timeout=10)
            if r.status_code == 200:
                return
            print(f"⚠️ Telegram hatası ({deneme+1}/3): {r.text}")
        except Exception as e:
            print(f"⚠️ Telegram bağlantı hatası ({deneme+1}/3): {e}")
        time.sleep(2)

def veri_cek(sembol, tf, limit):
    raw = bitstamp.fetch_ohlcv(sembol, timeframe=tf, limit=limit)
    df = pd.DataFrame(raw, columns=['Timestamp', 'Open', 'High', 'Low', 'Close', 'Volume'])
    df['Timestamp'] = pd.to_datetime(df['Timestamp'], unit='ms', utc=True)
    df.set_index('Timestamp', inplace=True)
    return df

def get_swings_np(h_vals, l_vals, window=3):
    n = len(h_vals)
    highs, lows = [], []
    if n < window * 2 + 1: return highs, lows
    for i in range(window, n - window):
        if h_vals[i] == h_vals[i-window:i+window+1].max(): highs.append((i, h_vals[i]))
        if l_vals[i] == l_vals[i-window:i+window+1].min(): lows.append((i, l_vals[i]))
    return highs, lows

def scan_tf_fast(o, h, l, c, tf_name, price, lookback=80):
    n = len(c)
    highs, lows = get_swings_np(h, l, window=3)
    ifvgs, destekleyiciler = [], []
    has_ssl, has_bsl = False, False

    if highs:
        sh_idx, sh_val = highs[-1]
        st_i = max(sh_idx + 1, n - 15)
        if np.any((h[st_i:] > sh_val) & (c[st_i:] < sh_val)): has_bsl = True
    if lows:
        sl_idx, sl_val = lows[-1]
        st_i = max(sl_idx + 1, n - 15)
        if np.any((l[st_i:] < sl_val) & (c[st_i:] > sl_val)): has_ssl = True

    start = max(3, n - lookback)
    for i in range(start, n - 1):
        age = n - 1 - i
        a_h, a_l, a_c = h[i+1:], l[i+1:], c[i+1:]

        if l[i] > h[i-2]:
            top, bot = l[i], h[i-2]
            broken = a_c < bot
            if broken.any():
                if price < top * (1 + YAKLASMA_PAYI) and age <= MAX_BOLGE_YASI:
                    brk_pos = np.argmax(broken)
                    p_h, p_c = a_h[brk_pos+1:], a_c[brk_pos+1:]
                    tests = np.sum((p_h >= bot) & (p_c <= top))
                    if tests <= 2:
                        st = "Onaylı" if tests == 1 else "Taze"
                        ifvgs.append((tf_name, "BEARISH", bot, top, st))
            else:
                tests = np.sum((a_l <= top) & (a_c >= bot))
                if tests <= 2:
                    destekleyiciler.append(("BULLISH", "FVG", bot, top))
                    if c[i-2] < o[i-2]:
                        pt = "IC" if l[i-2] < l[i-3] else "OB"
                        destekleyiciler.append(("BULLISH", pt, l[i-2], h[i-2]))

        if h[i] < l[i-2]:
            top, bot = l[i-2], h[i]
            broken = a_c > top
            if broken.any():
                if price > bot * (1 - YAKLASMA_PAYI) and age <= MAX_BOLGE_YASI:
                    brk_pos = np.argmax(broken)
                    p_l, p_c = a_l[brk_pos+1:], a_c[brk_pos+1:]
                    tests = np.sum((p_l <= top) & (p_c >= bot))
                    if tests <= 2:
                        st = "Onaylı" if tests == 1 else "Taze"
                        ifvgs.append((tf_name, "BULLISH", bot, top, st))
            else:
                tests = np.sum((a_h >= bot) & (a_c <= top))
                if tests <= 2:
                    destekleyiciler.append(("BEARISH", "FVG", bot, top))
                    if c[i-2] > o[i-2]:
                        pt = "IC" if h[i-2] > h[i-3] else "OB"
                        destekleyiciler.append(("BEARISH", pt, l[i-2], h[i-2]))
    return ifvgs, destekleyiciler, has_ssl, has_bsl, highs, lows

def piyasayi_tara():
    now_utc = datetime.now(timezone.utc)
    simdi_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    risk_usd = KASA_USD * RISK_ORANI

    # FİLTRE 2: 17:00-24:00 UTC Akşam Ölü Seansı Koruması
    if now_utc.hour >= MAX_UTC_SAAT:
        print(f"🌙 [{simdi_str}] Akşam ölü seansı (17:00-24:00 UTC). Tarama pas geçildi.")
        return

    print(f"🔎 [{simdi_str}] Final Kripto SMC taraması başladı...")
    sinyal_sayisi = 0

    for ad, sembol in PARITELER.items():
        try:
            d1  = veri_cek(sembol, '1d', 250)
            h4  = veri_cek(sembol, '4h', 100)
            h1  = veri_cek(sembol, '1h', 120)
            m15 = veri_cek(sembol, '15m', 30)

            d1['EMA50']  = d1['Close'].ewm(span=50, adjust=False).mean()
            d1['EMA200'] = d1['Close'].ewm(span=200, adjust=False).mean()
            d1_closed = d1.iloc[:-1]
            c_prev, e50, e200 = d1_closed['Close'].iloc[-1], d1_closed['EMA50'].iloc[-1], d1_closed['EMA200'].iloc[-1]

            if c_prev > e50 and c_prev > e200:
                bias = "BULLISH"
            elif c_prev < e50 and c_prev < e200:
                bias = "BEARISH"
            else:
                print(f"⚪ {ad}: NÖTR (EMA50-200 arası)")
                continue

            price = m15['Close'].iloc[-1]

            # FİLTRE 3: EMA50'den %20+ Aşırı Uzaklaşma Koruması
            ema_uzaklik = abs(price - e50) / e50 * 100
            if ema_uzaklik >= MAX_EMA50_UZAK:
                print(f"⚠️ {ad}: EMA50'den aşırı uzak (%{ema_uzaklik:.1f} >= %{MAX_EMA50_UZAK}). Pas geçildi.")
                continue

            w1 = d1_closed.resample('W').agg({'High':'max', 'Low':'min'}).dropna()
            dh, dl = get_swings_np(d1_closed['High'].values, d1_closed['Low'].values, window=2)
            last_dh = dh[-1][1] if dh else d1_closed['High'].tail(10).max()
            last_dl = dl[-1][1] if dl else d1_closed['Low'].tail(10).min()
            zone = "DISCOUNT" if price < (last_dh + last_dl) / 2 else "PREMIUM"

            pdh, pdl = d1_closed['High'].iloc[-1], d1_closed['Low'].iloc[-1]
            pwh = w1['High'].iloc[-2] if len(w1) >= 2 else np.nan
            pwl = w1['Low'].iloc[-2]  if len(w1) >= 2 else np.nan

            rec = h1.tail(24)
            asia = rec[(rec.index.hour >= 0) & (rec.index.hour < 7)]
            lon  = rec[(rec.index.hour >= 7) & (rec.index.hour < 12)]
            ah, al = (asia['High'].max(), asia['Low'].min()) if not asia.empty else (np.nan, np.nan)
            lh, ll = (lon['High'].max(),  lon['Low'].min())  if not lon.empty  else (np.nan, np.nan)

            r12 = h1.tail(12)
            ks_bull = any((not np.isnan(lv)) and ((r12['Low'] < lv) & (r12['Close'] > lv)).any() for lv in [al, ll, pdl, pwl])
            ks_bear = any((not np.isnan(lv)) and ((r12['High'] > lv) & (r12['Close'] < lv)).any() for lv in [ah, lh, pdh, pwh])

            h4_ifvgs, h4_dest, h4_ssl, h4_bsl, h4_sh, h4_sl = scan_tf_fast(
                h4['Open'].values, h4['High'].values, h4['Low'].values, h4['Close'].values, "H4", price, lookback=60
            )
            h1_ifvgs, h1_dest, h1_ssl, h1_bsl, h1_sh, h1_sl = scan_tf_fast(
                h1['Open'].values, h1['High'].values, h1['Low'].values, h1['Close'].values, "H1", price, lookback=80
            )
            any_ssl, any_bsl = (h4_ssl or h1_ssl), (h4_bsl or h1_bsl)
            tum_destekler = h4_dest + h1_dest

            adaylar = []
            for tf, yon_str, bot, top, st in (h4_ifvgs + h1_ifvgs):
                if yon_str != bias: continue
                is_bull = (yon_str == "BULLISH")
                icinde = (bot <= price <= top) or (is_bull and h1['Low'].iloc[-1] <= top and price >= bot) or ((not is_bull) and h1['High'].iloc[-1] >= bot and price <= top)
                if not icinde: continue

                tol = price * 0.005
                destek_var = any((d_yon == yon_str) and (d_bot - tol <= top) and (d_top + tol >= bot) for d_yon, d_tip, d_bot, d_top in tum_destekler)

                sc = 30 + (18 if tf == "H4" else 15)
                if (is_bull and any_ssl) or (not is_bull and any_bsl): sc += 10
                if (is_bull and ks_bull) or (not is_bull and ks_bear): sc += 10
                sc += (15 if st == "Onaylı" else 9)
                if (is_bull and zone == "DISCOUNT") or (not is_bull and zone == "PREMIUM"): sc += 7
                if destek_var: sc += 10

                if sc >= MIN_PUAN:
                    adaylar.append((sc, tf, is_bull, bot, top, st, destek_var))

            if not adaylar:
                print(f"ℹ️ {ad}: {bias} | Aktif 80+ kurulum yok.")
                continue

            adaylar.sort(key=lambda x: -x[0])
            sc, tf, is_bull, bot, top, st, destek_var = adaylar[0]

            # Kapanmış son M15 mumunda gövde dönüş onayı kontrolü
            m_o, m_h, m_l, m_c = m15['Open'].values, m15['High'].values, m15['Low'].values, m15['Close'].values
            m15_onay = (is_bull and m_c[-2] > m_h[-3] and m_c[-2] > m_o[-2]) or ((not is_bull) and m_c[-2] < m_l[-3] and m_c[-2] < m_o[-2])

            if SADECE_M15_ONAYLI and not m15_onay:
                print(f"⏳ {ad}: Bölgede ({sc}/100) ama M15 onayı henüz gelmedi.")
                continue

            giris = m_c[-2] if m15_onay else price
            if is_bull:
                alt_sw = [val for _, val in h1_sl if val < giris]
                liq_sl = min(alt_sw[-1] if alt_sw else bot, bot) * (1 - STOP_PAYI)
                sl_pct = (giris - liq_sl) / giris
                if sl_pct < MIN_STOP_PCT: liq_sl = giris * (1 - MIN_STOP_PCT); sl_pct = MIN_STOP_PCT
                if sl_pct > MAX_STOP_PCT: continue
                risk = giris - liq_sl
                aday_tp = [val for _, val in (h1_sh + h4_sh)] + [ah, lh, pdh, pwh]
                if not any((not np.isnan(lv)) and (lv > giris) and (MIN_RR <= (lv - giris) / risk <= MAX_RR) for lv in aday_tp): continue
                tp1 = giris + risk * TP1_RR
                tp2 = giris + risk * TP2_RR
            else:
                ust_sw = [val for _, val in h1_sh if val > giris]
                liq_sl = max(ust_sw[-1] if ust_sw else top, top) * (1 + STOP_PAYI)
                sl_pct = (liq_sl - giris) / giris
                if sl_pct < MIN_STOP_PCT: liq_sl = giris * (1 + MIN_STOP_PCT); sl_pct = MIN_STOP_PCT
                if sl_pct > MAX_STOP_PCT: continue
                risk = liq_sl - giris
                aday_tp = [val for _, val in (h1_sl + h4_sl)] + [al, ll, pdl, pwl]
                if not any((not np.isnan(lv)) and (lv < giris) and (MIN_RR <= (giris - lv) / risk <= MAX_RR) for lv in aday_tp): continue
                tp1 = giris - risk * TP1_RR
                tp2 = giris - risk * TP2_RR

            pozisyon_usd = risk_usd / sl_pct
            coin_adedi   = pozisyon_usd / giris
            yon_str = "🟢 LONG" if is_bull else "🔴 SHORT"
            tip_str = "iFVG + Destek" if destek_var else "Sadece iFVG"

            mesaj = (
                f"🚨 <b>KRİPTO SMC SİNYAL: {ad} | {yon_str}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⭐ <b>Puan:</b> {sc}/100 ({tf} {tip_str} - {st})\n"
                f"📌 <b>Durum:</b> ✅ M15 ONAYLI | {zone}\n"
                f"📍 <b>Giriş:</b> ${giris:.4f}\n"
                f"🛑 <b>Stop (SL):</b> ${liq_sl:.4f} (%{sl_pct*100:.2f})\n"
                f"🎯 <b>TP1 (1:{TP1_RR}):</b> ${tp1:.4f} <i>(%50 Kapat + Stop Girişe)</i>\n"
                f"🏆 <b>TP2 (1:{TP2_RR}):</b> ${tp2:.4f} <i>(Kalan %50)</i>\n"
                f"💰 <b>Pozisyon:</b> ${pozisyon_usd:,.0f} ({coin_adedi:.3f} {ad.replace('USD','')})\n"
                f"⚖️ <b>Risk:</b> ${risk_usd:.0f} (%{RISK_ORANI*100:.2f}) | EMA50 Uz: %{ema_uzaklik:.1f}\n"
                f"🕒 <i>{simdi_str}</i>"
            )

            telegram_gonder(mesaj)
            sinyal_sayisi += 1
            print(f"✅ Telegram bildirimi atıldı: {ad} ({yon_str})")

        except Exception as e:
            print(f"❌ {ad} hata: {e}")

    print(f"🏁 Tarama bitti. Gönderilen sinyal: {sinyal_sayisi}")

if __name__ == "__main__":
    if os.environ.get("TEST_MESAJI") == "true":
        telegram_gonder("✅ <b>Final Kripto SMC Botu Aktif!</b>\nPariteler: ETH, AVAX, SOL, XRP\nSaat: 00:00-17:00 UTC | Çıkış: TP1 1:1.25 (%50+BE) / TP2 1:2.5")
    piyasayi_tara()
