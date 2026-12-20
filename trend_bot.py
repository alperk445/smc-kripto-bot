import os
import json
import time
import ccxt
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

# ==============================================================================
# 1. AYARLAR (DC 40 | TRAIL 3.5 | %0.25 RİSK — 5 COİN)
# ==============================================================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

COINLER          = ["BTC/USD", "ETH/USD", "SOL/USD", "AVAX/USD", "XRP/USD"]
STATE_DOSYASI    = "trend_state.json"

KASA_USD         = 10000.0
RISK_ORANI       = 0.0025   # %0.25 ($25) -> 5 coin birlikte <%9 MTM DD
DONCHIAN_PER     = 40       # 40 H4 mumu (~6.6 gün) kırılım kanalı
ATR_PER          = 14
INIT_SL_MULT     = 2.5      # İlk stop: 2.5 x ATR
TRAIL_SL_MULT    = 3.5      # İz süren stop: 3.5 x ATR
MIN_SL_ADIM_R    = 0.15     # Gereksiz spam'ı önlemek için min 0.15R stop ilerlemesi

TSI_OFFSET       = timedelta(hours=3)

# ==============================================================================
# 2. YARDIMCI FONKSİYONLAR
# ==============================================================================
def fmt_fiyat(val):
    if val >= 1000:
        return f"${val:,.2f}"
    elif val >= 10:
        return f"${val:,.3f}"
    return f"${val:,.4f}"

def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Telegram bilgileri eksik, mesaj konsola yazıldı:\n", mesaj)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": mesaj, "parse_mode": "HTML"}
    for deneme in range(3):
        try:
            r = requests.post(url, json=payload, timeout=15)
            if r.status_code == 200:
                return
            print(f"Telegram HTTP {r.status_code}: {r.text}")
        except Exception as e:
            print(f"Telegram hata (deneme {deneme+1}): {e}")
        time.sleep(2)

def state_yukle():
    if os.path.exists(STATE_DOSYASI):
        try:
            with open(STATE_DOSYASI, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("positions", {})
                data.setdefault("last_ts", {})
                return data
        except Exception as e:
            print(f"State okuma hatası: {e}")
    return {"positions": {}, "last_ts": {}}

def state_kaydet(state):
    with open(STATE_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

def veri_cek(borsa, sembol):
    for deneme in range(3):
        try:
            ohlcv = borsa.fetch_ohlcv(sembol, timeframe="4h", limit=400)
            df = pd.DataFrame(ohlcv, columns=["ts", "Open", "High", "Low", "Close", "Volume"])
            df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
            df.set_index("ts", inplace=True)
            df = df.astype(float)

            # İndikatörler (shift(1) -> sıfır lookahead)
            h, l, c = df["High"], df["Low"], df["Close"]
            df["EMA200"]  = c.ewm(span=200, adjust=False).mean()
            tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
            df["ATR"]     = tr.ewm(alpha=1 / ATR_PER, adjust=False).mean()
            df["DC_High"] = h.shift(1).rolling(DONCHIAN_PER).max()
            df["DC_Low"]  = l.shift(1).rolling(DONCHIAN_PER).min()
            return df.dropna()
        except Exception as e:
            print(f"{sembol} veri hatası (deneme {deneme+1}): {e}")
            time.sleep(3)
    return pd.DataFrame()

# ==============================================================================
# 3. ANA BOT MOTORU
# ==============================================================================
def calistir():
    borsa = ccxt.kraken({"enableRateLimit": True})
    state = state_yukle()
    degisti = False

    print(f"🚀 Trend Botu Çalıştı ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})")

    for sembol in COINLER:
        df = veri_cek(borsa, sembol)
        if len(df) < 220:
            print(f"⚠️ {sembol}: Yetersiz veri.")
            continue

        # Son KAPANAN H4 mumu (iloc[-1] henüz açık olan mumdur, ona dokunmuyoruz)
        row = df.iloc[-2]
        mum_ts = df.index[-2]
        mum_ts_str = mum_ts.isoformat()

        # Aynı mum iki kez işlenmesin (manuel tetikleme koruması)
        if state["last_ts"].get(sembol) == mum_ts_str:
            print(f"⏭️ {sembol}: {mum_ts_str} mumu zaten işlendi.")
            continue

        coin_kisa = sembol.split("/")[0]
        kapanis_tsi = (mum_ts + timedelta(hours=4) + TSI_OFFSET)
        tsi_etiket  = kapanis_tsi.strftime("%d.%m.%Y-%H") + "TSI"

        o, h, l, c = row["Open"], row["High"], row["Low"], row["Close"]
        ema200, atr = row["EMA200"], row["ATR"]
        dc_h, dc_l  = row["DC_High"], row["DC_Low"]

        poz = state["positions"].get(sembol)
        kapandi_bu_mum = False

        # ------------------------------------------------------------------
        # A) AÇIK POZİSYON KONTROLÜ (STOP / ÇIKIŞ & İZ SÜREN GÜNCELLEME)
        # ------------------------------------------------------------------
        if poz is not None:
            yon   = poz["yon"]
            giris = poz["giris"]
            sl    = poz["sl"]
            risk  = poz["risk_fiyat"]
            tid   = poz["id"]

            stop_oldu = (yon == "LONG" and l <= sl) or (yon == "SHORT" and h >= sl)

            if stop_oldu:
                cikis = min(o, sl) if yon == "LONG" else max(o, sl)
                net_r = ((cikis - giris) / risk) if yon == "LONG" else ((giris - cikis) / risk)
                pnl_usd = net_r * poz["risk_usd"]
                ikon = "🟢" if net_r >= 0 else "🔴"
                durum = "KÂR İLE KAPANDI" if net_r >= 0 else "STOP OLDU"

                mesaj = (
                    f"{ikon} <b>TREND İŞLEM KAPANDI ({durum})</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                    f"📊 <b>Parite:</b> {sembol} | <b>{yon}</b>\n"
                    f"📌 <b>Giriş:</b> {fmt_fiyat(giris)}\n"
                    f"🏁 <b>Çıkış (SL):</b> {fmt_fiyat(cikis)}\n"
                    f"💰 <b>Sonuç:</b> <b>{net_r:+.2f}R ({pnl_usd:+.1f}$)</b>\n"
                    f"🕒 {kapanis_tsi.strftime('%d.%m.%Y %H:%M TSİ')}"
                )
                telegram_gonder(mesaj)
                del state["positions"][sembol]
                kapandi_bu_mum = True
                degisti = True
                print(f"✅ {tid} kapandı: {net_r:+.2f}R")

            else:
                # İz süren stop hesapla
                eski_uc = poz["uc"]
                yeni_uc = max(eski_uc, h) if yon == "LONG" else min(eski_uc, l)
                poz["uc"] = yeni_uc

                aday_sl = (yeni_uc - TRAIL_SL_MULT * atr) if yon == "LONG" else (yeni_uc + TRAIL_SL_MULT * atr)
                ilerleme_r = ((aday_sl - sl) / risk) if yon == "LONG" else ((sl - aday_sl) / risk)

                if ilerleme_r >= MIN_SL_ADIM_R:
                    kilit_r = ((aday_sl - giris) / risk) if yon == "LONG" else ((giris - aday_sl) / risk)
                    kilit_yazi = f"<b>+{kilit_r:.2f}R KÂR KİLİTLENDİ</b> 🔒" if kilit_r > 0 else f"Kalan Risk: {kilit_r:.2f}R"

                    mesaj = (
                        f"🔄 <b>STOP GÜNCELLEME (İZ SÜREN)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                        f"📊 <b>Parite:</b> {sembol} | <b>{yon}</b>\n"
                        f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>Güncel:</b> {fmt_fiyat(c)}\n"
                        f"🛑 <b>Eski Stop:</b> {fmt_fiyat(sl)}\n"
                        f"✅ <b>YENİ STOP:</b> <b>{fmt_fiyat(aday_sl)}</b>\n"
                        f"🛡️ <b>Durum:</b> {kilit_yazi}\n"
                        f"🕒 {kapanis_tsi.strftime('%d.%m.%Y %H:%M TSİ')}"
                    )
                    telegram_gonder(mesaj)
                    poz["sl"] = round(aday_sl, 6)
                    degisti = True
                    print(f"🔄 {tid} stop güncellendi: {sl} -> {aday_sl}")
                elif yeni_uc != eski_uc:
                    degisti = True

        # ------------------------------------------------------------------
        # B) YENİ KIRILIM KONTROLÜ (BOŞTAYSA VE BU MUMDA KAPANMADIYSA)
        # ------------------------------------------------------------------
        if (sembol not in state["positions"]) and (not kapandi_bu_mum):
            yeni_yon = None
            if c > dc_h and c > ema200:
                yeni_yon = "LONG"
            elif c < dc_l and c < ema200:
                yeni_yon = "SHORT"

            if yeni_yon is not None:
                risk_fiyat = INIT_SL_MULT * atr
                sl = (c - risk_fiyat) if yeni_yon == "LONG" else (c + risk_fiyat)
                sl_pct = (risk_fiyat / c) * 100
                risk_usd = KASA_USD * RISK_ORANI
                adet = risk_usd / risk_fiyat
                poz_usd = adet * c
                tid = f"{coin_kisa}-{tsi_etiket}"
                yon_ikon = "🟢 LONG" if yeni_yon == "LONG" else "🔴 SHORT"

                state["positions"][sembol] = {
                    "id": tid,
                    "yon": yeni_yon,
                    "giris": round(c, 6),
                    "sl": round(sl, 6),
                    "uc": round(h if yeni_yon == "LONG" else l, 6),
                    "risk_fiyat": round(risk_fiyat, 6),
                    "risk_usd": round(risk_usd, 2),
                    "acilis_tsi": kapanis_tsi.strftime("%d.%m.%Y %H:%M TSİ"),
                }

                mesaj = (
                    f"🚀 <b>YENİ H4 TREND SİNYALİ: {sembol} | {yon_ikon}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                    f"📌 <b>Giriş (Market):</b> {fmt_fiyat(c)}\n"
                    f"🛑 <b>İlk Stop (SL):</b> {fmt_fiyat(sl)} (%{sl_pct:.2f})\n"
                    f"🎯 <b>Hedef (TP):</b> Açık (İz Süren Stop takip edecek)\n"
                    f"💰 <b>Pozisyon:</b> ${poz_usd:,.0f} ({adet:.4f} {coin_kisa})\n"
                    f"⚖️ <b>Risk:</b> ${risk_usd:.0f} (%{RISK_ORANI*100:.2f}) | DC40 + EMA200\n"
                    f"🕒 {kapanis_tsi.strftime('%d.%m.%Y %H:%M TSİ')}"
                )
                telegram_gonder(mesaj)
                degisti = True
                print(f"🚀 Yeni işlem açıldı: {tid} ({yeni_yon})")

        state["last_ts"][sembol] = mum_ts_str
        degisti = True

    if degisti:
        state_kaydet(state)
        print("💾 trend_state.json güncellendi.")

if __name__ == "__main__":
    calistir()
