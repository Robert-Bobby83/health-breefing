import os
import io
import re
import json
import time
import base64
import hashlib
import zipfile
import sqlite3
import tempfile
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# 1. Aktuelles deutsches Datum bestimmen
tz = ZoneInfo("Europe/Berlin")
today = datetime.now(tz).date()
today_str = today.isoformat()
oldest_str = (today - timedelta(days=30)).isoformat()

is_sunday = (today.weekday() == 6)
is_first_of_month = (today.day == 1)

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
dashboard_password = os.environ["DASHBOARD_PASSWORD"].strip()

DASHBOARD_URL = "https://robert-bobby83.github.io/health-breefing/"

# 3b. Bestehende verschlüsselte Historie aus data.json laden (falls vorhanden)
def load_existing_history(filepath, password):
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if payload.get("encrypted"):
            salt = base64.b64decode(payload["salt"])
            iv = base64.b64decode(payload["iv"])
            ct = base64.b64decode(payload["ciphertext"])
            key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100000, dklen=32)
            plain = AESGCM(key).decrypt(iv, ct, None)
            data = json.loads(plain.decode("utf-8"))
        else:
            data = payload

        if "entries" in data and isinstance(data["entries"], dict):
            return data["entries"]
        # Migration vom alten Einzel-Tag-Format
        if "date" in data:
            parts = data["date"].split(".")
            iso = f"{parts[2]}-{parts[1]}-{parts[0]}" if len(parts) == 3 else today_str
            return {iso: {"daily": data}}
    except Exception as e:
        print(f"⚠️ Bestehende Historie konnte nicht geladen werden (starte frisch): {e}")
    return {}

history_entries = load_existing_history("data.json", dashboard_password)

# 4. Daten von Intervals.icu (Garmin – letzte 30 Tage) abrufen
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

# 4b. Daten von Sleep as Android abrufen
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

# 4c. Waagen-Daten aus openScale abrufen (letzte 35 Messungen für 30-Tage-Trend)
def format_ts(ts):
    if isinstance(ts, (int, float)):
        if ts > 1e11:
            return datetime.fromtimestamp(ts / 1000, tz).strftime("%Y-%m-%d %H:%M")
        return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")
    return str(ts)

def parse_openscale_zip(zip_bytes):
    with tempfile.TemporaryDirectory() as tmpdir:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            zf.extractall(tmpdir)

        db_candidates = [
            n for n in names
            if not n.endswith("/")
            and not n.lower().endswith(("-wal", "-shm", "-journal", ".txt", ".json"))
        ]
        db_rel = next((n for n in db_candidates if n.lower().endswith(".db")), db_candidates[0] if db_candidates else None)
        if not db_rel:
            return []

        db_path = os.path.join(tmpdir, db_rel)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        type_map = {}
        for tr in cur.execute("SELECT id, identity, name FROM MeasurementType").fetchall():
            tkey = (tr["identity"] or tr["name"] or str(tr["id"])).upper()
            type_map[tr["id"]] = tkey

        m_rows = cur.execute("SELECT id, timestamp FROM Measurement ORDER BY timestamp DESC LIMIT 35").fetchall()
        results = []
        for mr in m_rows:
            item = {"datum": format_ts(mr["timestamp"])}
            v_rows = cur.execute(
                "SELECT typeId, floatValue, intValue FROM MeasurementValue WHERE measurementId = ?",
                (mr["id"],)
            ).fetchall()
            for vr in v_rows:
                tkey = type_map.get(vr["typeId"], "")
                val = vr["floatValue"] if vr["floatValue"] is not None else vr["intValue"]
                if val is not None and val != 0:
                    clean_key = tkey.replace("BUILTIN.", "")
                    if clean_key in ("WEIGHT", "BODY_FAT", "WATER", "MUSCLE", "BONE", "BMI", "LBM", "VISCERAL_FAT"):
                        item[clean_key.lower()] = round(float(val), 2)
            if len(item) > 1:
                results.append(item)

        conn.close()
        return results

openscale_data = []
if sleep_android_url:
    try:
        sep = "&" if "?" in sleep_android_url else "?"
        os_url = f"{sleep_android_url}{sep}source=openscale"
        os_resp = requests.get(os_url, timeout=30)
        os_resp.raise_for_status()
        os_json = os_resp.json()
        if "zip_base64" in os_json:
            zip_bytes = base64.b64decode(os_json["zip_base64"])
            openscale_data = parse_openscale_zip(zip_bytes)
            print(f"✅ openScale Daten geladen ({len(openscale_data)} Messungen).")
    except Exception as e:
        print(f"⚠️ Konnte openScale Daten nicht abrufen: {e}")

# 5. Gemini-Helfer mit Modell-Fallback + Auto-Retry
with open("prompt.txt", "r", encoding="utf-8") as f:
    master_prompt = f.read()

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

def call_gemini_json(prompt_text):
    payload = {"contents": [{"parts": [{"text": prompt_text}]}]}
    last_error = None
    for model_name in preferred_models[:4]:
        print(f"🤖 Versuche Gemini-Modell: {model_name}")
        gemini_url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={gemini_key}"
        for attempt in range(1, 3):
            try:
                g_resp = requests.post(gemini_url, json=payload, timeout=50)
                if g_resp.status_code in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {g_resp.status_code}"
                    time.sleep(5)
                    continue
                g_resp.raise_for_status()
                raw = g_resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                clean = re.sub(r"^```json\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE | re.MULTILINE)
                return json.loads(clean)
            except Exception as e:
                last_error = e
                time.sleep(5)
    raise RuntimeError(f"Alle Gemini-Modelle fehlgeschlagen: {last_error}")

base_schema = """
WICHTIG: Antworte AUSSCHLIESSLICH mit einem validen JSON-Objekt (ohne Markdown-Codeblöcke, ohne Text davor oder danach) in exakt diesem Format:
{
  "date": "DD.MM.YYYY",
  "hero": {
    "score": 82,
    "badge": "Solide Basis",
    "title": "Sleep Score",
    "summary": "Maximal 2 kurze, knackige Sätze zur Qualität & Entwicklung."
  },
  "sleep": {
    "duration": "7h 53m",
    "time_range": "01:07 – 09:01 Uhr",
    "rating": "3,8 / 5 ★",
    "deep_sleep_pct": 20,
    "deep_sleep_label": "20 % (~1h 33m)",
    "interruptions": "2 kurze Wachphasen",
    "interruptions_note": "Ruhiger Verlauf",
    "snore": "38,5 Min.",
    "snore_note": "16 Episoden erkannt",
    "breathing_events": "13–14 / Min. • 3 Events",
    "events_badge": "RDI 1.0/h • Unbedenklich"
  },
  "garmin": {
    "status_pill": "Garmin • Live",
    "resting_hr": 54,
    "hrv": 62,
    "hrv_note": "Ausgeglichen",
    "spo2": 97,
    "sleep_score": 82,
    "score_note": "Gute Erholung"
  },
  "body": {
    "weight_trend": "↑ +0,7 kg",
    "kfa_trend": "↑ +0,6 %",
    "muscle_trend": "↓ -0,3 %",
    "water_note": "Hydriert"
  },
  "coach": {
    "summary": "Sehr kompakte Einordnung in maximal 2–3 kurzen Sätzen (Ziel: 75 kg bis April 2027, Fettabbau bei Muskelerhalt).",
    "checklist": [
      "Konkreter Fokus 1",
      "Konkreter Fokus 2",
      "Konkreter Fokus 3",
      "Konkreter Fokus 4"
    ]
  }
}
"""

data_block = (
    f"Heutiges Datum: {today_str}\n\n"
    f"--- GARMIN / INTERVALS.ICU (letzte 30 Tage) ---\n{json.dumps(cleaned_days, ensure_ascii=False)}\n\n"
    f"--- SLEEP AS ANDROID ---\n{json.dumps(sleep_android_data, ensure_ascii=False)}\n\n"
    f"--- OPENSCALE WAAGE (letzte 35 Messungen) ---\n{json.dumps(openscale_data, ensure_ascii=False)}"
)

# 5a. Tagesbericht erstellen
daily_prompt = (
    f"{master_prompt}\n\n{base_schema}\n\n"
    f"AUFGABE: Erstelle den TAGESBERICHT für heute ({today.strftime('%d.%m.%Y')}).\n"
    f"REGEL FÜR hero.score: Wenn in Garmin für heute ein 'schlaf_score' vorhanden ist, nimm EXAKT diesen Wert; sonst berechne ihn realistisch (0-100) aus Sleep as Android.\n\n"
    f"{data_block}"
)
daily_data = call_gemini_json(daily_prompt)
daily_data["openscale_history"] = openscale_data if isinstance(openscale_data, list) else []

today_entry = {"daily": daily_data}

# 5b. Sonntags: Automatischer 7-Tage-Wochenbericht
if is_sunday:
    print("📊 Sonntag erkannt – erstelle 7-Tage-Wochenbericht...")
    weekly_prompt = (
        f"{master_prompt}\n\n{base_schema}\n\n"
        f"AUFGABE: Erstelle den WOCHENBERICHT (Entwicklung der letzten 7 Tage bis {today.strftime('%d.%m.%Y')}) im EXAKT gleichen JSON-Format.\n"
        f"- hero.title: 'Wochen-Score (7 Tage)', hero.badge: 'Wochen-Bilanz'\n"
        f"- Alle Schlaf-, Garmin- und Körperwerte als 7-Tage-Durchschnitt bzw. Entwicklung im Vergleich zur Vorwoche (z.B. Ø 7h 35m, Ø 23:45 – 07:20 Uhr, Gewichts- & KFA-Delta der letzten 7 Tage).\n"
        f"- coach.checklist: 4 konkrete Wochen-Ziele für die kommende Woche.\n\n"
        f"{data_block}"
    )
    weekly_data = call_gemini_json(weekly_prompt)
    weekly_data["openscale_history"] = openscale_data[:14] if isinstance(openscale_data, list) else []
    today_entry["weekly"] = weekly_data

# 5c. Am 1. des Monats: Automatischer 30-Tage-Monatsrückblick
if is_first_of_month:
    print("📆 Monatserster erkannt – erstelle 30-Tage-Monatsrückblick...")
    monthly_prompt = (
        f"{master_prompt}\n\n{base_schema}\n\n"
        f"AUFGABE: Erstelle den MONATSRÜCKBLICK (Entwicklung der letzten 30 Tage bis {today.strftime('%d.%m.%Y')}) im EXAKT gleichen JSON-Format.\n"
        f"- hero.title: 'Monats-Score (30 Tage)', hero.badge: 'Monats-Rückblick'\n"
        f"- Alle Schlaf-, Garmin- und Körperwerte als 30-Tage-Durchschnitt bzw. Monats-Entwicklung (Gewichts-, KFA- & Muskel-Delta der letzten 30 Tage).\n"
        f"- coach.checklist: 4 konkrete Monats-Meilensteine Richtung Ziel April 2027 (75 kg).\n\n"
        f"{data_block}"
    )
    monthly_data = call_gemini_json(monthly_prompt)
    monthly_data["openscale_history"] = openscale_data if isinstance(openscale_data, list) else []
    today_entry["monthly"] = monthly_data

# In Historie speichern & AES-256-GCM verschlüsseln
history_entries[today_str] = today_entry
full_store = {
    "latest_date": today_str,
    "entries": history_entries
}

salt = os.urandom(16)
iv = os.urandom(12)
key = hashlib.pbkdf2_hmac("sha256", dashboard_password.encode("utf-8"), salt, 100000, dklen=32)
ciphertext = AESGCM(key).encrypt(iv, json.dumps(full_store, ensure_ascii=False).encode("utf-8"), None)

encrypted_payload = {
    "encrypted": True,
    "salt": base64.b64encode(salt).decode("ascii"),
    "iv": base64.b64encode(iv).decode("ascii"),
    "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
}

with open("data.json", "w", encoding="utf-8") as f:
    json.dump(encrypted_payload, f, indent=2)
print(f"🔐 data.json erfolgreich verschlüsselt & gespeichert ({len(history_entries)} Tage im Archiv)!")

# 6. Kurzen Telegram-Ping mit Direkt-Button (Mini-App ohne Nachfrage) senden
tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
live_link = f"{DASHBOARD_URL}?v={int(time.time())}"
extras = []
if is_sunday:
    extras.append("📊 Wochenbericht")
if is_first_of_month:
    extras.append("📆 Monatsrückblick")
extra_txt = f" inkl. {' & '.join(extras)}" if extras else ""

tg_payload = {
    "chat_id": tg_chat_id,
    "text": f"☀️ <b>Dein Health-Dashboard für heute ({today.strftime('%d.%m.%Y')}){extra_txt} ist bereit!</b>",
    "parse_mode": "HTML",
    "reply_markup": {
        "inline_keyboard": [[{"text": "🔐 Dashboard öffnen", "web_app": {"url": live_link}}]]
    }
}

tg_resp = requests.post(tg_url, json=tg_payload, timeout=30)
tg_resp.raise_for_status()

# 7. Heutiges Datum als erledigt markieren
with open(last_run_file, "w", encoding="utf-8") as f:
    f.write(today_str)
print("✅ Telegram-Link erfolgreich gesendet!")
