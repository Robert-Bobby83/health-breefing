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

# 4. Daten der letzten 8 Tage von Intervals.icu (Garmin) abrufen
url = f"https://intervals.icu/api/v1/athlete/{athlete_id}/wellness?oldest={oldest_str}&newest={today_str}"
resp = requests.get(url, auth=("API_KEY", intervals_key), timeout=30)
resp.raise_for_status()
wellness_data = resp.json()

# Nur relevante, nicht-leere Felder pro Tag aufbereiten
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

# 5. Prompt laden und mit Daten kombinieren
with open("prompt.txt", "r", encoding="utf-8") as f:
    master_prompt = f.read()

full_prompt = (
    f"{master_prompt}\n\n"
    f"Heutiges Datum: {today_str}\n"
    f"Hier sind die Rohdaten der letzten Tage (neuestes Datum ganz unten):\n"
    f"{json.dumps(cleaned_days, ensure_ascii=False, indent=2)}"
)

# 6. Gemini API aufrufen (mit Auto-Modellsuche + Auto-Retry bei Server-Aussetzern)
models_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={gemini_key}"
m_resp = requests.get(models_url, timeout=30)
m_resp.raise_for_status()
models = m_resp.json().get("models", [])

excluded = ("tts", "image", "audio", "live", "embedding", "aqa", "imagen", "veo", "lite", "computer-use", "robotics")
text_models = [
    m["name"] for m in models
    if "generateContent" in m.get("supportedGenerationMethods", [])
    and not any(x in m["name"].lower() for x in excluded)
]

chosen_model = next(
    (name for name in text_models if "flash" in name.lower()),
    text_models[0] if text_models else None
)
print(f"Nutze Gemini-Modell: {chosen_model}")

gemini_url = f"https://generativelanguage.googleapis.com/v1beta/{chosen_model}:generateContent?key={gemini_key}"
gemini_payload = {"contents": [{"parts": [{"text": full_prompt}]}]}

briefing_text = None
max_attempts = 4

for attempt in range(1, max_attempts + 1):
    try:
        g_resp = requests.post(gemini_url, json=gemini_payload, timeout=60)
        if g_resp.status_code in (429, 500, 502, 503, 504):
            print(f"⚠️ Gemini-Server kurz überlastet (Status {g_resp.status_code}) – Versuch {attempt}/{max_attempts}.")
            if attempt < max_attempts:
                print("⏳ Warte 10 Sekunden und versuche es erneut...")
                time.sleep(10)
                continue
        g_resp.raise_for_status()
        briefing_text = g_resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        break
    except requests.exceptions.RequestException as e:
        print(f"⚠️ Verbindungsfehler bei Versuch {attempt}/{max_attempts}: {e}")
        if attempt < max_attempts:
            print("⏳ Warte 10 Sekunden und versuche es erneut...")
            time.sleep(10)
        else:
            raise

# 7. An Telegram senden (mit automatischem Fallback, falls Formatierung hakt)
tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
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

# 8. Heutiges Datum als erledigt markieren
with open(last_run_file, "w", encoding="utf-8") as f:
    f.write(today_str)

print("✅ Briefing erfolgreich an Telegram gesendet!")
