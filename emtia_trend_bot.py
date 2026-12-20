import os
import json
import time
import pandas as pd
import numpy as np
import requests
from datetime import datetime, timezone, timedelta
import warnings

warnings.filterwarnings("ignore")

# ==============================================================================
# 1. FINAL EMTİA H4 TREND BOT AYARLARI (24 AY OANDA BACKTESTİYLE KİLİTLENDİ)
# ==============================================================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
OANDA_API_KEY    = os.environ.get("OANDA_API_KEY")
OANDA_BASE_URL   = "https://api-fxpractice.oanda.com/v3"
STATE_DOSYASI    = "emtia_trend_state.json"

KASA_USD         = 10000.0   # Fon hesabı bakiyesi ($)
RISK_ORANI       = 0.005     # %0.5 risk ($50)
DC_LEN           = 40        # Donchian Kanalı (40 H4 mumu)
ATR_PERIYOT      = 14        # ATR periyodu
TRAIL_MULT       = 4.0       # İz süren stop çarpanı (4.0 x ATR)

TSI_OFFSET       = timedelta(hours=3)

PARITELER = {
    "XAUUSD": {"oanda": "XAU_USD",   "kontrat": 100.0},  # 1 Lot = 100 ons
    "USOIL":  {"oanda": "WTICO_USD", "kontrat": 100.0},  # 1 Lot = 100 varil
}

# ==============================================================================
# 2. YARDIMCI FONKSİYONLAR & HAFIZA (STATE)
# ==============================================================================
def fmt_fiyat(val):
    return f"${val:,.2f}"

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
                data.setdefault("last_h4_ts", {})
                return data
        except Exception as e:
            print(f"⚠️ State okuma hatası: {e}")
    return {"positions": {}, "last_h4_ts": {}}

def state_kaydet(state):
    with open(STATE_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

def oanda_h4_cek(instrument, count=120):
    if not OANDA_API_KEY:
        raise ValueError("OANDA_API_KEY eksik!")
    url = f"{OANDA_BASE_URL}/instruments/{instrument}/candles"
    headers = {"Authorization": f"Bearer {OANDA_API_KEY}"}
    params = {
        "granularity": "H4",
        "count": count,
        "price": "B",
        "alignmentTimezone": "America/New_York",
        "dailyAlignment": 17,
    }
    for deneme in range(3):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=15)
            if r.status_code == 200:
                candles = r.json().get("candles", [])
                rows = []
                for c in candles:
                    if not c.get("complete", False):
                        continue
                    b = c["bid"]
                    rows.append({
                        "Timestamp": pd.to_datetime(c["time"], utc=True),
                        "Open":  float(b["o"]),
                        "High":  float(b["h"]),
                        "Low":   float(b["l"]),
                        "Close": float(b["c"]),
                    })
                df = pd.DataFrame(rows).drop_duplicates("Timestamp").set_index("Timestamp").sort_index()
                prev_c = df["Close"].shift(1)
                tr = pd.concat([
                    df["High"] - df["Low"],
                    (df["High"] - prev_c).abs(),
                    (df["Low"] - prev_c).abs()
                ], axis=1).max(axis=1)
                df["ATR"]  = tr.rolling(ATR_PERIYOT).mean()
                df["DC_H"] = df["High"].shift(1).rolling(DC_LEN).max()
                df["DC_L"] = df["Low"].shift(1).rolling(DC_LEN).min()
                return df
            print(f"⚠️ OANDA API ({deneme+1}/3) HTTP {r.status_code}: {r.text}")
        except Exception as e:
            print(f"⚠️ OANDA bağlantı hatası ({deneme+1}/3): {e}")
        time.sleep(2)
    raise RuntimeError(f"OANDA H4 verisi alınamadı: {instrument}")

# ==============================================================================
# 3. ANA TARAMA & İZ SÜREN STOP MOTORU
# ==============================================================================
def piyasayi_tara():
    now_utc   = datetime.now(timezone.utc)
    simdi_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    risk_usd  = KASA_USD * RISK_ORANI

    # Hafta sonu (Cumartesi & Pazar 21:00 UTC öncesi) kapalı
    if now_utc.weekday() == 5 or (now_utc.weekday() == 6 and now_utc.hour < 21):
        print(f"🛌 [{simdi_str}] Emtia piyasası hafta sonu kapalı.")
        return

    print(f"🔎 [{simdi_str}] Emtia H4 Trend (DC {DC_LEN} | Trail {TRAIL_MULT}) taraması başladı...")
    state = state_yukle()
    degisti = False
    sinyal_sayisi = 0

    for ad, cfg in PARITELER.items():
        try:
            df = oanda_h4_cek(cfg["oanda"], count=120)
            if len(df) < DC_LEN + 20:
                print(f"⚠️ {ad}: Yetersiz H4 verisi ({len(df)} mum).")
                continue

            son_ts = df.index[-1]
            son_ts_str = son_ts.isoformat()

            # ------------------------------------------------------------------
            # A) AÇIK POZİSYON TAKİBİ (STOP & TRAILING STOP GÜNCELLEME)
            # ------------------------------------------------------------------
            if ad in state["positions"]:
                poz = state["positions"][ad]
                last_eval = pd.Timestamp(poz["last_eval_ts"])
                yeni_mumlar = df[df.index > last_eval]

                if not yeni_mumlar.empty:
                    yon       = poz["yon"]
                    giris     = poz["giris"]
                    risk      = poz["risk"]
                    p_risk_usd = poz["risk_usd"]
                    tid       = poz["id"]
                    eski_sl   = poz["sl"]
                    sl_degisti = False
                    kapandi    = False

                    for ts, row in yeni_mumlar.iterrows():
                        h, l, atr = row["High"], row["Low"], row["ATR"]
                        kapanis_tsi = (ts + timedelta(hours=4) + TSI_OFFSET).strftime("%d.%m.%Y %H:%M TSİ")
                        poz["last_eval_ts"] = ts.isoformat()
                        degisti = True

                        if yon == "LONG":
                            if l <= poz["sl"]:
                                cikis = poz["sl"]
                                net_r = (cikis - giris) / risk
                                pnl   = net_r * p_risk_usd
                                baslik = "🏆 <b>EMTİA TREND KÂRLI KAPANDI!</b>" if net_r >= 0 else "🔴 <b>EMTİA TREND STOP OLDU</b>"
                                telegram_gonder(
                                    f"{baslik}\n"
                                    f"━━━━━━━━━━━━━━━━━━\n"
                                    f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                                    f"📊 <b>Varlık:</b> {ad} | <b>LONG</b>\n"
                                    f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>Çıkış (SL):</b> {fmt_fiyat(cikis)}\n"
                                    f"💰 <b>Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                                    f"🔓 <i>{ad} yeni trend kırılımlarına açıldı.</i>\n"
                                    f"🕒 <i>{kapanis_tsi}</i>"
                                )
                                del state["positions"][ad]
                                kapandi = True
                                print(f"🏁 {tid} kapandı ({net_r:+.2f}R).")
                                break
                            else:
                                if h > poz["peak"]:
                                    poz["peak"] = float(h)
                                if pd.notna(atr) and atr > 0:
                                    yeni_sl = poz["peak"] - TRAIL_MULT * float(atr)
                                    if yeni_sl > poz["sl"]:
                                        poz["sl"] = round(yeni_sl, 4)
                                        sl_degisti = True
                        else:
                            if h >= poz["sl"]:
                                cikis = poz["sl"]
                                net_r = (giris - cikis) / risk
                                pnl   = net_r * p_risk_usd
                                baslik = "🏆 <b>EMTİA TREND KÂRLI KAPANDI!</b>" if net_r >= 0 else "🔴 <b>EMTİA TREND STOP OLDU</b>"
                                telegram_gonder(
                                    f"{baslik}\n"
                                    f"━━━━━━━━━━━━━━━━━━\n"
                                    f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                                    f"📊 <b>Varlık:</b> {ad} | <b>SHORT</b>\n"
                                    f"📌 <b>Giriş:</b> {fmt_fiyat(giris)} | <b>Çıkış (SL):</b> {fmt_fiyat(cikis)}\n"
                                    f"💰 <b>Sonuç:</b> <b>{net_r:+.2f}R ({pnl:+.1f}$)</b>\n"
                                    f"🔓 <i>{ad} yeni trend kırılımlarına açıldı.</i>\n"
                                    f"🕒 <i>{kapanis_tsi}</i>"
                                )
                                del state["positions"][ad]
                                kapandi = True
                                print(f"🏁 {tid} kapandı ({net_r:+.2f}R).")
                                break
                            else:
                                if l < poz["peak"]:
                                    poz["peak"] = float(l)
                                if pd.notna(atr) and atr > 0:
                                    yeni_sl = poz["peak"] + TRAIL_MULT * float(atr)
                                    if yeni_sl < poz["sl"]:
                                        poz["sl"] = round(yeni_sl, 4)
                                        sl_degisti = True

                    # Stop lehimize kaydıysa bildirim gönder
                    if (not kapandi) and sl_degisti:
                        kilitli_r = ((poz["sl"] - giris) / risk) if yon == "LONG" else ((giris - poz["sl"]) / risk)
                        durum_not = f"🛡️ <b>Kâr Kilitlendi ({kilitli_r:+.2f}R)</b>" if kilitli_r >= 0 else f"📉 Risk Azaltıldı ({kilitli_r:+.2f}R)"
                        son_kapanis_tsi = (son_ts + timedelta(hours=4) + TSI_OFFSET).strftime("%d.%m.%Y %H:%M TSİ")
                        telegram_gonder(
                            f"🔄 <b>STOP GÜNCELLE (TRAILING STOP): {ad}</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                            f"📊 <b>Yön:</b> {yon} | <b>Giriş:</b> {fmt_fiyat(giris)}\n"
                            f"🛑 <b>Eski SL:</b> {fmt_fiyat(eski_sl)} ➡️ <b>Yeni SL: {fmt_fiyat(poz['sl'])}</b>\n"
                            f"{durum_not}\n"
                            f"🕒 <i>{son_kapanis_tsi}</i>"
                        )
                        print(f"🔄 {tid} SL güncellendi: {eski_sl:.2f} -> {poz['sl']:.2f}")

                # İşlem hâlâ açıksa yeni giriş arama
                if ad in state["positions"]:
                    state["last_h4_ts"][ad] = son_ts_str
                    print(f"🔒 {ad}: Aktif işlem ({state['positions'][ad]['id']}) devam ediyor.")
                    continue

            # ------------------------------------------------------------------
            # B) YENİ H4 DONCHIAN KIRILIM TARAMASI
            # ------------------------------------------------------------------
            if state["last_h4_ts"].get(ad) == son_ts_str:
                print(f"⏭️ {ad}: Son H4 mumu ({son_ts_str}) zaten tarandı.")
                continue

            son = df.iloc[-1]
            c, h, l, atr, dc_h, dc_l = son["Close"], son["High"], son["Low"], son["ATR"], son["DC_H"], son["DC_L"]
            state["last_h4_ts"][ad] = son_ts_str
            degisti = True

            if pd.isna(atr) or atr <= 0 or pd.isna(dc_h) or pd.isna(dc_l):
                continue

            yon_kod = None
            if c > dc_h:
                yon_kod = "LONG"
            elif c < dc_l:
                yon_kod = "SHORT"
            else:
                print(f"ℹ️ {ad}: Kırılım yok (Fiyat: {c:.2f} | Kanal: {dc_l:.2f} - {dc_h:.2f})")
                continue

            giris = float(c)
            risk  = TRAIL_MULT * float(atr)
            sl    = (giris - risk) if yon_kod == "LONG" else (giris + risk)
            peak  = float(h) if yon_kod == "LONG" else float(l)
            sl_pct = (risk / giris) * 100

            lot = (risk_usd / risk) / cfg["kontrat"]
            kapanis_tsi = son_ts + timedelta(hours=4) + TSI_OFFSET
            tid = f"{ad}-{kapanis_tsi.strftime('%d.%m.%Y-%H%M')}TSI"
            yon_str = "🟢 LONG" if yon_kod == "LONG" else "🔴 SHORT"

            state["positions"][ad] = {
                "id": tid,
                "yon": yon_kod,
                "giris": round(giris, 4),
                "sl": round(sl, 4),
                "risk": round(risk, 4),
                "peak": round(peak, 4),
                "risk_usd": round(float(risk_usd), 2),
                "last_eval_ts": son_ts_str,
                "acilis_tsi": kapanis_tsi.strftime("%d.%m.%Y %H:%M TSİ"),
            }

            lot_uyari = " <i>(Min 0.01 lota yuvarla)</i>" if lot < 0.01 else ""
            mesaj = (
                f"🚀 <b>EMTİA H4 TREND SİNYAL: {ad} | {yon_str}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"🏷️ <b>İşlem Adı:</b> <code>{tid}</code>\n"
                f"📈 <b>Strateji:</b> DC {DC_LEN} Kırılım | Trail {TRAIL_MULT}×ATR\n"
                f"📍 <b>Giriş (H4 Kapanış):</b> {fmt_fiyat(giris)}\n"
                f"🛑 <b>İlk Stop (SL):</b> {fmt_fiyat(sl)} (%{sl_pct:.2f})\n"
                f"🎯 <b>Hedef:</b> <i>Sabit TP yok — İz Süren Stop ile takip</i>\n"
                f"📦 <b>Lot Büyüklüğü:</b> {lot:.2f} Lot{lot_uyari}\n"
                f"⚖️ <b>Risk:</b> ${risk_usd:.0f} (%{RISK_ORANI*100:.2f}) | ATR(14): ${atr:.2f}\n"
                f"🕒 <i>{kapanis_tsi.strftime('%d.%m.%Y %H:%M TSİ')}</i>"
            )

            telegram_gonder(mesaj)
            sinyal_sayisi += 1
            print(f"✅ Telegram bildirimi atıldı: {tid} ({yon_kod})")

        except Exception as e:
            print(f"❌ {ad} hata: {e}")

    if degisti:
        state_kaydet(state)
        print("💾 emtia_trend_state.json güncellendi.")

    print(f"🏁 Emtia H4 Trend taraması bitti. Yeni sinyal: {sinyal_sayisi}")

if __name__ == "__main__":
    if os.environ.get("TEST_MESAJI") == "true":
        telegram_gonder(
            f"✅ <b>Emtia H4 Trend Botu Aktif!</b>\n"
            f"Varlıklar: XAUUSD (100 ons), USOIL (100 varil)\n"
            f"Kurulum: DC {DC_LEN} | Trail {TRAIL_MULT}×ATR | Risk: %{RISK_ORANI*100:.2f}"
        )
    piyasayi_tara()
