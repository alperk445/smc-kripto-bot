import os
import json
import time
import requests
from datetime import datetime, timezone

TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
DECISIONS_FILE   = "tg_decisions.json"


def _tg_post(method, payload=None, timeout=10):
    if not TELEGRAM_TOKEN:
        print("⚠️ TELEGRAM_TOKEN ortam değişkeni boş!")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    for deneme in range(3):
        try:
            r = requests.post(url, json=(payload or {}), timeout=timeout)
            if r.status_code == 200:
                return r.json()
            print(f"⚠️ Telegram {method} HTTP {r.status_code}: {r.text}")
            if r.status_code == 409 and method == "getUpdates":
                print("🔧 Webhook çakışması tespit edildi, deleteWebhook deneniyor...")
                requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteWebhook",
                    json={"drop_pending_updates": False},
                    timeout=10,
                )
                time.sleep(1)
                continue
            if r.status_code == 400:
                return None
        except Exception as e:
            print(f"⚠️ Telegram {method} bağlantı hatası ({deneme+1}/3): {e}")
        time.sleep(1.5)
    return None


def telegram_gonder(mesaj, reply_to=None):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID eksik!\n", mesaj)
        return None
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mesaj,
        "parse_mode": "HTML",
    }
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    res = _tg_post("sendMessage", payload)
    return res["result"]["message_id"] if res and res.get("ok") else None


def telegram_gonder_butonlu(mesaj, tid):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID eksik!\n", mesaj)
        return None
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mesaj,
        "parse_mode": "HTML",
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "✅ İşlemi Aldım", "callback_data": f"ACT|ACCEPT|{tid}"},
                {"text": "❌ Almadım",      "callback_data": f"ACT|REJECT|{tid}"},
            ]]
        },
    }
    res = _tg_post("sendMessage", payload)
    return res["result"]["message_id"] if res and res.get("ok") else None


def butonlari_kaldir(msg_id):
    if not msg_id or not TELEGRAM_CHAT_ID:
        return
    _tg_post("editMessageReplyMarkup", {
        "chat_id": TELEGRAM_CHAT_ID,
        "message_id": msg_id,
        "reply_markup": {"inline_keyboard": []},
    })


def decisions_yukle():
    if os.path.exists(DECISIONS_FILE):
        try:
            with open(DECISIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("last_update_id", 0)
                data.setdefault("decisions", {})
                return data
        except Exception as e:
            print(f"⚠️ {DECISIONS_FILE} okuma hatası: {e}")
    return {"last_update_id": 0, "decisions": {}}


def decisions_kaydet(data):
    if len(data["decisions"]) > 300:
        keys = list(data["decisions"].keys())[-300:]
        data["decisions"] = {k: data["decisions"][k] for k in keys}
    with open(DECISIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def karar_kontrol(tid):
    data = decisions_yukle()
    item = data["decisions"].get(tid)
    return item["action"] if item else "pending"


def sync_telegram_decisions():
    if not TELEGRAM_TOKEN:
        print("⚠️ sync_telegram_decisions: TELEGRAM_TOKEN yok.")
        return False
    try:
        # Teşhis bilgisi: hangi bot ve webhook/kuyruk durumu
        me = _tg_post("getMe")
        if me and me.get("ok"):
            print(f"🤖 Bot: @{me['result'].get('username')}")
        wh = _tg_post("getWebhookInfo")
        if wh and wh.get("ok"):
            wi = wh["result"]
            print(f"🌐 Webhook: '{wi.get('url', '')}' | Bekleyen: {wi.get('pending_update_count', 0)}")

        data = decisions_yukle()
        last_id = data.get("last_update_id", 0)
        payload = {"timeout": 2}
        if last_id > 0:
            payload["offset"] = last_id + 1

        res = _tg_post("getUpdates", payload, timeout=12)
        if not res or not res.get("ok"):
            print(f"⚠️ Telegram getUpdates yanıtı başarısız: {res}")
            return False

        updates = res.get("result", [])
        print(f"📩 Telegram getUpdates: {len(updates)} kayıt geldi (last_id={last_id})")
        if not updates:
            return False

        degisti = False
        now_iso = datetime.now(timezone.utc).isoformat()

        for upd in updates:
            uid = upd.get("update_id", 0)
            turler = [k for k in upd.keys() if k != "update_id"]
            print(f"📦 Update #{uid}: türler={turler}")
            if uid > data["last_update_id"]:
                data["last_update_id"] = uid
                degisti = True

            cb = upd.get("callback_query")
            if not cb:
                continue

            cb_id = cb.get("id")
            cb_data = cb.get("data", "")
            msg = cb.get("message", {})
            msg_id = msg.get("message_id")
            print(f"🔘 Buton tıklaması yakalandı: {cb_data} (msg_id={msg_id})")

            if not cb_data.startswith("ACT|"):
                continue

            parts = cb_data.split("|", 2)
            if len(parts) != 3:
                continue
            _, action_raw, tid = parts
            action = "accepted" if action_raw == "ACCEPT" else "rejected"

            if tid in data["decisions"]:
                butonlari_kaldir(msg_id)
                continue

            data["decisions"][tid] = {"action": action, "ts": now_iso}
            degisti = True

            _tg_post("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "✅ Takibe alındı" if action == "accepted" else "❌ Pas geçildi",
            })
            butonlari_kaldir(msg_id)

            if action == "accepted":
                telegram_gonder(
                    f"✅ <b>TAKİBE ALINDI:</b> <code>{tid}</code>\n"
                    f"<i>TP / SL / İz Süren Stop bildirimleri bu işlem için aktif.</i>",
                    reply_to=msg_id,
                )
            else:
                telegram_gonder(
                    f"❌ <b>PAS GEÇİLDİ:</b> <code>{tid}</code>\n"
                    f"<i>Bu işlem takip edilmeyecek, parite kilidi açıldı.</i>",
                    reply_to=msg_id,
                )

        if degisti:
            decisions_kaydet(data)
            print("💾 tg_decisions.json güncellendi.")
        return degisti

    except Exception as e:
        print(f"⚠️ Telegram karar senkronizasyon hatası (tarama devam ediyor): {e}")
        return False
