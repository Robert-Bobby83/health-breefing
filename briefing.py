import os
import json
import time
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# 1. Aktuelles deutsches Datum bestimmen
tz = ZoneInfo("Europe/Berlin")
today = datetime.now(tz).date()
today_str = today.isoformat()
oldest_str = (today - timedelta(days=7)).isoformat()

# 2. 11:00-Uhr-Sicherheitsnetz: Doppel-Push verhindern
event_name = os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch")
last_run_file = "last_run.txt"

if event_name == "schedule" and os.path.exists(last_run_file):
    with open(last_run_file, "r", encoding="utf-8") as f:
        if f.read().strip() == today_str:
            print(f"Briefing für {today_str} wurde heute bereits manuell gesendet. Überspringe 11:00-Uhr-Fallback.")
            exit(0)

# 3. Secrets laden
athlete_id = os.environ["INTERVALS_ATHLETE_ID"].strip()
intervals_key = os.environ["INTERVALS_API_KEY"].strip()
gemini_key = os.environ["GEMINI_API_KEY"].strip()
tg_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
tg_chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
sleep_android_url = os.environ.get("SLEEP_ANDROID_URL", "").strip()

# 4. Daten der letzten 8 Tage von Intervals.icu (Garmin) abrufen
url = f"https://intervals.icu/api/v1/athlete/{athlete_id}/wellness?oldest={oldest_str}&newest={today_str}"
resp = requests.get(url, auth=("API_KEY", intervals_key), timeout=30)
resp.raise_for_status()
wellness_data = resp.json()

cleaned_days = []
for day in wellness_data:
    entry = {"datum": day.get("id")}
    if day.get("sleepSecs"):
        mins = round(day["sleepSecs"] / 60)
        entry["schlafdauer"] = f"{mins // 60}h {mins % 60:02d}m"
    for field, label in [
        ("sleepScore", "schlaf_score"),
        ("restingHR", "ruhepuls_bpm"),
        ("hrv", "hfv_ms"),
        ("respiration", "atemfrequenz"),
        ("spO2", "spo2_prozent"),
        ("weight", "gewicht_kg"),
        ("bodyFat", "kfa_prozent"),
        ("sleepQuality", "schlafqualitaet"),
        ("readiness", "readiness"),
    ]:
        if day.get(field) is not None:
            entry[label] = day[field]
    cleaned_days.append(entry)

# 4b. Daten der letzten 7 Nächte von Sleep as Android (Google Drive Brücke) abrufen
sleep_android_data = []
if sleep_android_url:
    try:
        sa_resp = requests.get(sleep_android_url, timeout=30)
        sa_resp.raise_for_status()
        sleep_android_data = sa_resp.json()
        print(f"✅ Sleep as Android Daten geladen ({len(sleep_android_data) if isinstance(sleep_android_data, list) else 1} Einträge).")
    except Exception as e:
        print(f"⚠️ Konnte Sleep as Android Daten nicht abrufen: {e}")
        sleep_android_data = {"hinweis": f"Abruf fehlgeschlagen: {e}"}

# 5. Prompt laden und mit beiden Datenquellen kombinieren
with open("prompt.txt", "r", encoding="utf-8") as f:
    master_prompt = f.read()

full_prompt = (
    f"{master_prompt}\n\n"
    f"Heutiges Datum: {today_str}\n\n"
    f"--- DATENQUELLE 1: GARMIN / INTERVALS.ICU (letzte Tage, neuestes Datum unten) ---\n"
    f"{json.dumps(cleaned_days, ensure_ascii=False, indent=2)}\n\n"
    f"--- DATENQUELLE 2: SLEEP AS ANDROID (letzte 7 Nächte, neueste Nacht oben) ---\n"
    f"{json.dumps(sleep_android_data, ensure_ascii=False, indent=2)}"
)

# 6. Gemini API aufrufen (mit Modell-Fallback + Auto-Retry)
models_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={gemini_key}"
m_resp = requests.get(models_url, timeout=30)
m_resp.raise_for_status()
models = m_resp.json().get("models", [])

excluded = ("tts", "image", "audio", "live", "embedding", "aqa", "imagen", "veo", "computer-use", "robotics")
text_models = [
    m["name"] for m in models
    if "generateContent" in m.get("supportedGenerationMethods", [])
    and not any(x in m["name"].lower() for x in excluded)
]

preferred_models = (
    [m for m in text_models if "flash" in m.lower() and "lite" not in m.lower()]
    + [m for m in text_models if "flash" in m.lower() and "lite" in m.lower()]
    + [m for m in text_models if "flash" not in m.lower()]
)

gemini_payload = {"contents": [{"parts": [{"text": full_prompt}]}]}
briefing_text = None
last_error = None

for model_name in preferred_models[:4]:
    print(f"🤖 Versuche Gemini-Modell: {model_name}")
    gemini_url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={gemini_key}"
    for attempt in range(1, 3):
        try:
            g_resp = requests.post(gemini_url, json=gemini_payload, timeout=45)
            if g_resp.status_code in (429, 500, 502, 503, 504):
                print(f"⚠️ {model_name} überlastet (Status {g_resp.status_code}) – Versuch {attempt}/2.")
                last_error = f"HTTP {g_resp.status_code} bei {model_name}"
                time.sleep(5)
                continue
            g_resp.raise_for_status()
            briefing_text = g_resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            break
        except requests.exceptions.RequestException as e:
            print(f"⚠️ Fehler bei {model_name} (Versuch {attempt}/2): {e}")
            last_error = e
            time.sleep(5)
    if briefing_text:
        break

if not briefing_text:
    raise RuntimeError(f"Alle Gemini-Modelle fehlgeschlagen. Letzter Fehler: {last_error}")

# 7. An Telegram senden (mit Auto-Retry + Markdown-Fallback)
tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
tg_sent = False

for attempt in range(1, 4):
    try:
        tg_resp = requests.post(
            tg_url,
            json={"chat_id": tg_chat_id, "text": briefing_text, "parse_mode": "Markdown"},
            timeout=30,
        )
        if not tg_resp.ok:
            tg_resp = requests.post(
                tg_url,
                json={"chat_id": tg_chat_id, "text": briefing_text},
                timeout=30,
            )
            tg_resp.raise_for_status()
        tg_sent = True
        break
    except requests.exceptions.RequestException as e:
        print(f"⚠️ Telegram-Verbindungsfehler (Versuch {attempt}/3): {e}")
        if attempt < 3:
            time.sleep(5)
        else:
            raise

# 8. Heutiges Datum als erledigt markieren
if tg_sent:
    with open(last_run_file, "w", encoding="utf-8") as f:
        f.write(today_str)
    print("✅ Briefing erfolgreich an Telegram gesendet!")
