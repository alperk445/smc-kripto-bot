import os
import json
import time
import ccxt
import pandas as pd
import numpy as np
import requests
from datetime import datetime, timezone, timedelta
import warnings

warnings.filterwarnings("ignore")

# ==============================================================================
# 1. FINAL KRİPTO BOT AYARLARI (2 YILLIK BACKTESTLE KİLİTLENEN KURALLAR)
# ==============================================================================
TELEGRAM_TOKEN    = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID  = os.environ.get("TELEGRAM_CHAT_ID")
STATE_DOSYASI     = "smc_state.json"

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
MAX_UTC_SAAT      = 17        # 17:00-24:00 UTC Akşam Ölü Seansı YASAK (sadece yeni girişler)
MAX_EMA50_UZAK    = 20.0      # EMA50'den %20+ aşırı uzaklaşma YASAK

TSI_OFFSET        = timedelta(hours=3)

PARITELER = {
    "ETHUSD":  "ETH/USD",
    "AVAXUSD": "AVAX/USD",
    "SOLUSD":  "SOL/USD",
    "XRPUSD":  "XRP/USD",
}

bitstamp = ccxt.bitstamp({"enableRateLimit": True})

# ==============================================================================
# 2. YARDIMCI FONKSİYONLAR & HAFIZA (STATE)
# ==============================================================================
def fmt_fiyat(val):
    if val >= 1000:
        return f"${val:,.2f}"
    elif val >= 10:
        return f"${val:,.3f}"
    return f"${val:,.4f}"

def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID eksik!\n", mesaj)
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

def state_yukle():
    if os.path.exists(STATE_DOSYASI):
        try:
            with open(STATE_DOSYASI, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("positions", {})
                data.setdefault("used_zones", [])
                data.setdefault("last_m15_ts", {})
                return data
        except Exception as e:
            print(f"⚠️ State okuma hatası: {e}")
    return {"positions": {}, "used_zones": [], "last_m15_ts": {}}

def state_kaydet(state):
    # Dosyanın gereksiz büyümesini önle (son 300 kutuyu sakla)
    if len(state["used_zones"]) > 300:
        state["used_zones"] = state["used_zones"][-300:]
    with open(STATE_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

def veri_cek(sembol, tf, limit):
    for deneme in range(3):
        try:
            raw = bitstamp.fetch_ohlcv(sembol, timeframe=tf, limit=limit)
            df = pd.DataFrame(raw, columns=['Timestamp', 'Open', 'High', 'Low', 'Close', 'Volume'])
            df['Timestamp'] = pd.to_datetime(df['Timestamp'], unit='ms', utc=True)
            df.set_index('Timestamp', inplace=True)
            return df.astype(float)
        except Exception as e:
            print(f"⚠️ {sembol} ({tf}) veri hatası ({deneme+1}/3): {e}")
            time.sleep(2)
    raise RuntimeError(f"{sembol} ({tf}) verisi alınamadı.")

def get_swings_np(h_vals, l_vals, window=3):
    n = len(h_vals)
    highs, lows = [], []
    if n < window * 2 + 1:
        return highs, lows
    for i in range(window, n - window):
        if h_vals[i] == h_vals[i-window:i+window+1].max():
            highs.append((i, h_vals[i]))
        if l_vals[i] == l_vals[i-window:i+window+1].min():
            lows.append((i, l_vals[i]))
    return highs, lows

def scan_tf_fast(o, h, l, c, ts_index, tf_name, price, lookback=80):
    n = len(c)
    highs, lows = get_swings_np(h, l, window=3)
    ifvgs, destekleyiciler = [], []
    has_ssl, has_bsl = False, False

    if highs:
        sh_idx, sh_val = highs[-1]
        st_i = max(sh_idx + 1, n - 15)
        if np.any((h[st_i:] > sh_val) & (c[st_i:] < sh_val)):
            has_bsl = True
    if lows:
        sl_idx, sl_val = lows[-1]
        st_i = max(sl_idx + 1, n - 15)
        if np.any((l[st_i:] < sl_val) & (c[st_i:] > sl_val)):
            has_ssl = True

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
                        zid = f"{tf_name}_{ts_index[i].isoformat()}_S"
                        ifvgs.append((tf_name, "BEARISH", bot, top, st, zid))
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
                        zid = f"{tf_name}_{ts_index[i].isoformat()}_L"
                        ifvgs.append((tf_name, "BULLISH", bot, top, st, zid))
            else:
                tests = np.sum((a_h >= bot) & (a_c <= top))
                if tests <= 2:
                    destekleyiciler.append(("BEARISH", "FVG", bot, top))
                    if c[i-2] > o[i-2]:
                        pt = "IC" if h[i-2] > h[i-3] else "OB"
                        destekleyiciler.append(("BEARISH", pt, l[i-2], h[i-2]))
    return ifvgs, destekleyiciler, has_ssl, has_bsl, highs, lows

# ==============================================================================
# 3. AÇIK POZİSYON TAKİBİ (TP1/BE, TP2, SL — 7/24 AKTİF)
# ==============================================================================
def acik_pozisyonlari_kontrol_et(state):
    degisti = False
    kapandi_pariteler = set()

    for ad in list(state["positions"].keys()):
        poz = state["positions"][ad]
        sembol = PARITELER.get(ad)
        if not sembol:
            continue

        try:
            m15 = veri_cek(sembol, "15m", 40)
            m15_closed = m15.iloc[:-1]  # Sadece kapanmış M15 mumları
            last_eval = pd.Timestamp(poz["last_eval_ts"])
            yeni_mumlar = m15_closed[m15_closed.index > last_eval]

            if yeni_mumlar.empty:
                continue

            yon      = poz["yon"]
            giris    = poz["giris"]
            sl       = poz["sl"]
            tp1      = poz["tp1"]
            tp2      = poz["tp2"]
            risk_usd = poz["risk_usd"]
            tid      = poz["id"]

            for ts, row in yeni_mumlar.iterrows():
                h, l = row["High"], row["Low"]
                kapanis_tsi = (ts + timedelta(minutes=15) + TSI_OFFSET).strftime("%d.%m.%Y %H:%M TSİ")
                poz["last_eval_ts"] = ts.isoformat()
                degisti = True

                if not poz["tp1_hit"]:
                    sl_vurdu  = (yon == "LONG" and l <= sl)  or (yon == "SHORT" and h >= sl)
                    tp2_vurdu = (yon == "LONG" and h >= tp2) or (yon == "SHORT" and l <= tp2)
                    tp1_vurdu = (yon == "LONG" and h >= tp1) or (yon == "SHORT" and l <= tp1)

                    if sl_vurdu:
                        net_r = -1.0
                        pnl   = net_r * risk_usd
                        telegram_gonder(
                            f"🔴 <b>KRİPTO SMC İŞLEM KAPANDI (STOP OLDU)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Parite:</b> {ad} | <b>{yon}</b>\n"
                            f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>SL:</b> {fmt_fiyat(sl)}\n"
                            f"💰 <b>Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                            f"🔓 <i>{ad} işlem kilidi açıldı.</i>\n"
                            f"🕒 <i>{kapanis_tsi}</i>"
                        )
                        del state["positions"][ad]
                        kapandi_pariteler.add(ad)
                        print(f"🔴 {tid} STOP oldu.")
                        break

                    elif tp2_vurdu:
                        net_r = 0.5 * TP1_RR + 0.5 * TP2_RR
                        pnl   = net_r * risk_usd
                        telegram_gonder(
                            f"🏆 <b>KRİPTO SMC İŞLEM KAPANDI (TAM HEDEF TP2!)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Parite:</b> {ad} | <b>{yon}</b>\n"
                            f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>TP2:</b> {fmt_fiyat(tp2)}\n"
                            f"💰 <b>Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                            f"🔓 <i>{ad} işlem kilidi açıldı.</i>\n"
                            f"🕒 <i>{kapanis_tsi}</i>"
                        )
                        del state["positions"][ad]
                        kapandi_pariteler.add(ad)
                        print(f"🏆 {tid} tek mumda TP2 vurdu.")
                        break

                    elif tp1_vurdu:
                        poz["tp1_hit"] = True
                        poz["sl"] = giris
                        sl = giris
                        telegram_gonder(
                            f"🎯 <b>TP1 VURULDU — %50 KAPAT + STOP GİRİŞE (BE) ÇEK!</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Parite:</b> {ad} | <b>{yon}</b>\n"
                            f"✅ <b>TP1 (1:{TP1_RR}):</b> {fmt_fiyat(tp1)} <i>(%50 kâr al: +{0.5*TP1_RR:.2f}R)</i>\n"
                            f"🛡️ <b>Yeni Stop (BE):</b> <b>{fmt_fiyat(giris)}</b> <i>(Risk sıfırlandı)</i>\n"
                            f"🏆 <b>Kalan %50 Hedef (TP2):</b> {fmt_fiyat(tp2)}\n"
                            f"🔒 <i>İşlem tam kapanana kadar {ad} kilitli kalmaya devam edecek.</i>\n"
                            f"🕒 <i>{kapanis_tsi}</i>"
                        )
                        print(f"🎯 {tid} TP1 vurdu, BE çekildi.")

                else:
                    be_vurdu  = (yon == "LONG" and l <= giris) or (yon == "SHORT" and h >= giris)
                    tp2_vurdu = (yon == "LONG" and h >= tp2)   or (yon == "SHORT" and l <= tp2)

                    if be_vurdu:
                        net_r = 0.5 * TP1_RR
                        pnl   = net_r * risk_usd
                        telegram_gonder(
                            f"🟡 <b>KRİPTO SMC İŞLEM KAPANDI (KALAN %50 BE)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Parite:</b> {ad} | <b>{yon}</b>\n"
                            f"📌 <b>Giriş / BE Çıkış:</b> {fmt_fiyat(giris)}\n"
                            f"💰 <b>Toplam Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                            f"🔓 <i>{ad} işlem kilidi açıldı.</i>\n"
                            f"🕒 <i>{kapanis_tsi}</i>"
                        )
                        del state["positions"][ad]
                        kapandi_pariteler.add(ad)
                        print(f"🟡 {tid} kalan %50 BE kapandı.")
                        break

                    elif tp2_vurdu:
                        net_r = 0.5 * TP1_RR + 0.5 * TP2_RR
                        pnl   = net_r * risk_usd
                        telegram_gonder(
                            f"🏆 <b>KRİPTO SMC İŞLEM KAPANDI (TP2 HEDEF!)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Parite:</b> {ad} | <b>{yon}</b>\n"
                            f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>TP2:</b> {fmt_fiyat(tp2)}\n"
                            f"💰 <b>Toplam Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                            f"🔓 <i>{ad} işlem kilidi açıldı.</i>\n"
                            f"🕒 <i>{kapanis_tsi}</i>"
                        )
                        del state["positions"][ad]
                        kapandi_pariteler.add(ad)
                        print(f"🏆 {tid} TP2 ile kapandı.")
                        break

        except Exception as e:
            print(f"❌ {ad} açık işlem kontrol hatası: {e}")

    return degisti, kapandi_pariteler

# ==============================================================================
# 4. ANA TARAMA MOTORU
# ==============================================================================
def piyasayi_tara():
    now_utc   = datetime.now(timezone.utc)
    simdi_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    risk_usd  = KASA_USD * RISK_ORANI

    state = state_yukle()
    degisti, kapandi_pariteler = acik_pozisyonlari_kontrol_et(state)

    # FİLTRE 2: 17:00-24:00 UTC Akşam Ölü Seansı Koruması (Sadece yeni girişleri durdurur)
    if now_utc.hour >= MAX_UTC_SAAT:
        print(f"🌙 [{simdi_str}] Akşam ölü seansı (17:00-24:00 UTC). Sadece açık işlemler kontrol edildi.")
        if degisti:
            state_kaydet(state)
        return

    print(f"🔎 [{simdi_str}] Final Kripto SMC taraması başladı...")
    sinyal_sayisi = 0
    used_zones = set(state["used_zones"])

    for ad, sembol in PARITELER.items():
        # KİLİT 1: Paritede aktif işlem varsa (veya tam bu taramada kapandıysa) yeni işlem arama
        if ad in state["positions"]:
            print(f"🔒 {ad}: Aktif işlem ({state['positions'][ad]['id']}) devam ediyor. Pas geçildi.")
            continue
        if ad in kapandi_pariteler:
            print(f"⏳ {ad}: İşlem az önce kapandı, bir sonraki M15 mumunda taranacak.")
            continue

        try:
            d1  = veri_cek(sembol, '1d', 250)
            h4  = veri_cek(sembol, '4h', 100)
            h1  = veri_cek(sembol, '1h', 120)
            m15 = veri_cek(sembol, '15m', 30)

            son_m15_ts = m15.index[-2]
            son_m15_str = son_m15_ts.isoformat()
            if state["last_m15_ts"].get(ad) == son_m15_str:
                print(f"⏭️ {ad}: Bu M15 mumu ({son_m15_str}) zaten tarandı.")
                continue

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
                state["last_m15_ts"][ad] = son_m15_str
                degisti = True
                continue

            price = m15['Close'].iloc[-1]

            # FİLTRE 3: EMA50'den %20+ Aşırı Uzaklaşma Koruması
            ema_uzaklik = abs(price - e50) / e50 * 100
            if ema_uzaklik >= MAX_EMA50_UZAK:
                print(f"⚠️ {ad}: EMA50'den aşırı uzak (%{ema_uzaklik:.1f} >= %{MAX_EMA50_UZAK}). Pas geçildi.")
                state["last_m15_ts"][ad] = son_m15_str
                degisti = True
                continue

            w1 = d1_closed.resample('W').agg({'High': 'max', 'Low': 'min'}).dropna()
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
                h4['Open'].values, h4['High'].values, h4['Low'].values, h4['Close'].values, h4.index, "H4", price, lookback=60
            )
            h1_ifvgs, h1_dest, h1_ssl, h1_bsl, h1_sh, h1_sl = scan_tf_fast(
                h1['Open'].values, h1['High'].values, h1['Low'].values, h1['Close'].values, h1.index, "H1", price, lookback=80
            )
            any_ssl, any_bsl = (h4_ssl or h1_ssl), (h4_bsl or h1_bsl)
            tum_destekler = h4_dest + h1_dest

            adaylar = []
            for tf, yon_str, bot, top, st, zid in (h4_ifvgs + h1_ifvgs):
                if yon_str != bias:
                    continue
                # KİLİT 2: Kullanılmış kutu tekrar sinyal üretmez
                zone_key = f"{ad}_{zid}"
                if zone_key in used_zones:
                    continue

                is_bull = (yon_str == "BULLISH")
                icinde = (bot <= price <= top) or (is_bull and h1['Low'].iloc[-1] <= top and price >= bot) or ((not is_bull) and h1['High'].iloc[-1] >= bot and price <= top)
                if not icinde:
                    continue

                tol = price * 0.005
                destek_var = any((d_yon == yon_str) and (d_bot - tol <= top) and (d_top + tol >= bot) for d_yon, d_tip, d_bot, d_top in tum_destekler)

                sc = 30 + (18 if tf == "H4" else 15)
                if (is_bull and any_ssl) or (not is_bull and any_bsl): sc += 10
                if (is_bull and ks_bull) or (not is_bull and ks_bear): sc += 10
                sc += (15 if st == "Onaylı" else 9)
                if (is_bull and zone == "DISCOUNT") or (not is_bull and zone == "PREMIUM"): sc += 7
                if destek_var: sc += 10

                if sc >= MIN_PUAN:
                    adaylar.append((sc, tf, is_bull, bot, top, st, destek_var, zone_key))

            state["last_m15_ts"][ad] = son_m15_str
            degisti = True

            if not adaylar:
                print(f"ℹ️ {ad}: {bias} | Aktif yeni 80+ kurulum yok.")
                continue

            adaylar.sort(key=lambda x: -x[0])
            sc, tf, is_bull, bot, top, st, destek_var, zone_key = adaylar[0]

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
                if sl_pct < MIN_STOP_PCT:
                    liq_sl = giris * (1 - MIN_STOP_PCT)
                    sl_pct = MIN_STOP_PCT
                if sl_pct > MAX_STOP_PCT:
                    continue
                risk = giris - liq_sl
                aday_tp = [val for _, val in (h1_sh + h4_sh)] + [ah, lh, pdh, pwh]
                if not any((not np.isnan(lv)) and (lv > giris) and (MIN_RR <= (lv - giris) / risk <= MAX_RR) for lv in aday_tp):
                    continue
                tp1 = giris + risk * TP1_RR
                tp2 = giris + risk * TP2_RR
            else:
                ust_sw = [val for _, val in h1_sh if val > giris]
                liq_sl = max(ust_sw[-1] if ust_sw else top, top) * (1 + STOP_PAYI)
                sl_pct = (liq_sl - giris) / giris
                if sl_pct < MIN_STOP_PCT:
                    liq_sl = giris * (1 + MIN_STOP_PCT)
                    sl_pct = MIN_STOP_PCT
                if sl_pct > MAX_STOP_PCT:
                    continue
                risk = liq_sl - giris
                aday_tp = [val for _, val in (h1_sl + h4_sl)] + [al, ll, pdl, pwl]
                if not any((not np.isnan(lv)) and (lv < giris) and (MIN_RR <= (giris - lv) / risk <= MAX_RR) for lv in aday_tp):
                    continue
                tp1 = giris - risk * TP1_RR
                tp2 = giris - risk * TP2_RR

            pozisyon_usd = risk_usd / sl_pct
            coin_kisa    = ad.replace("USD", "")
            coin_adedi   = pozisyon_usd / giris
            yon_str      = "🟢 LONG" if is_bull else "🔴 SHORT"
            yon_kod      = "LONG" if is_bull else "SHORT"
            tip_str      = "iFVG + Destek" if destek_var else "Sadece iFVG"

            kapanis_tsi  = son_m15_ts + timedelta(minutes=15) + TSI_OFFSET
            tid          = f"{coin_kisa}-{kapanis_tsi.strftime('%d.%m.%Y-%H%M')}TSI"

            # İşlemi ve kutuyu hafızaya kaydet (Kilit aktif)
            state["positions"][ad] = {
                "id": tid,
                "yon": yon_kod,
                "giris": round(float(giris), 6),
                "sl": round(float(liq_sl), 6),
                "tp1": round(float(tp1), 6),
                "tp2": round(float(tp2), 6),
                "tp1_hit": False,
                "risk_usd": round(float(risk_usd), 2),
                "zone_key": zone_key,
                "last_eval_ts": son_m15_str,
                "acilis_tsi": kapanis_tsi.strftime("%d.%m.%Y %H:%M TSİ"),
            }
            state["used_zones"].append(zone_key)
            used_zones.add(zone_key)

            mesaj = (
                f"🚨 <b>KRİPTO SMC SİNYAL: {ad} | {yon_str}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                f"⭐ <b>Puan:</b> {sc}/100 ({tf} {tip_str} - {st})\n"
                f"📌 <b>Durum:</b> ✅ M15 ONAYLI | {zone}\n"
                f"📍 <b>Giriş:</b> {fmt_fiyat(giris)}\n"
                f"🛑 <b>Stop (SL):</b> {fmt_fiyat(liq_sl)} (%{sl_pct*100:.2f})\n"
                f"🎯 <b>TP1 (1:{TP1_RR}):</b> {fmt_fiyat(tp1)} <i>(%50 Kapat + Stop Girişe)</i>\n"
                f"🏆 <b>TP2 (1:{TP2_RR}):</b> {fmt_fiyat(tp2)} <i>(Kalan %50)</i>\n"
                f"💰 <b>Pozisyon:</b> ${pozisyon_usd:,.0f} ({coin_adedi:.3f} {coin_kisa})\n"
                f"⚖️ <b>Risk:</b> ${risk_usd:.0f} (%{RISK_ORANI*100:.2f}) | EMA50 Uz: %{ema_uzaklik:.1f}\n"
                f"🕒 <i>{kapanis_tsi.strftime('%d.%m.%Y %H:%M TSİ')}</i>"
            )

            telegram_gonder(mesaj)
            sinyal_sayisi += 1
            print(f"✅ Telegram bildirimi atıldı: {tid} ({yon_kod})")

        except Exception as e:
            print(f"❌ {ad} hata: {e}")

    if degisti:
        state_kaydet(state)
        print("💾 smc_state.json güncellendi.")

    print(f"🏁 Tarama bitti. Gönderilen sinyal: {sinyal_sayisi}")

if __name__ == "__main__":
    if os.environ.get("TEST_MESAJI") == "true":
        telegram_gonder("✅ <b>Final Kripto SMC Botu Aktif (Kilitli Sürüm)!</b>\nPariteler: ETH, AVAX, SOL, XRP\nKilit: Tam Kapanış + Zone_ID | TP1/BE/TP2 Bildirimli")
    piyasayi_tara()
