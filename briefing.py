import os
import io
import json
import time
import base64
import zipfile
import sqlite3
import tempfile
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

# 4c. Waagen-Daten aus openScale (Google Drive Backup-ZIP) abrufen
def format_ts(ts):
    if isinstance(ts, (int, float)):
        if ts > 1e11:
            return datetime.fromtimestamp(ts / 1000, tz).strftime("%Y-%m-%d %H:%M")
        return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")
    return str(ts)

def find_col(cols, candidates):
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None

def parse_openscale_zip(zip_bytes):
    with tempfile.TemporaryDirectory() as tmpdir:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            zf.extractall(tmpdir)

        # Haupt-DB-Datei finden (keine -wal / -shm Dateien)
        db_candidates = [
            n for n in names
            if not n.endswith("/")
            and not n.lower().endswith(("-wal", "-shm", "-journal", ".txt", ".json"))
        ]
        db_rel = next((n for n in db_candidates if n.lower().endswith(".db")), db_candidates[0] if db_candidates else None)
        if not db_rel:
            return {"hinweis": f"Keine DB im ZIP gefunden. Inhalt: {names}"}

        db_path = os.path.join(tmpdir, db_rel)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        tables = {r[0].lower(): r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        results = []

        # Schema A: Klassisches openScale (scaleMeasurements)
        if "scalemeasurements" in tables:
            tbl = tables["scalemeasurements"]
            rows = cur.execute(f"SELECT * FROM '{tbl}' ORDER BY datetime DESC LIMIT 14").fetchall()
            for r in rows:
                d = dict(r)
                item = {"datum": format_ts(d.get("datetime"))}
                for k, label in [
                    ("weight", "gewicht_kg"), ("fat", "kfa_prozent"),
                    ("water", "wasser_prozent"), ("muscle", "muskeln_prozent"),
                    ("bone", "knochen_kg"), ("lbm", "lbm_kg"), ("bmi", "bmi")
                ]:
                    val = d.get(k)
                    if val is not None and val != 0:
                        item[label] = round(float(val), 2)
                results.append(item)

        # Schema B: Neues openScale 3.x (flexibel für Singular/Plural & Unterstriche)
        else:
            m_tbl = next((v for k, v in tables.items() if k in ("measurement", "measurements")), None)
            v_tbl = next((v for k, v in tables.items() if k in ("measurementvalue", "measurement_value", "measurementvalues", "measurement_values")), None)
            t_tbl = next((v for k, v in tables.items() if k in ("measurementtype", "measurement_type", "measurementtypes", "measurement_types")), None)

            if m_tbl and v_tbl and t_tbl:
                t_cols = [r[1] for r in cur.execute(f"PRAGMA table_info('{t_tbl}')").fetchall()]
                t_id_col = find_col(t_cols, ["id", "typeId", "type_id"])
                t_key_col = find_col(t_cols, ["key", "name", "typeKey", "type_key"])

                type_map = {}
                for tr in cur.execute(f"SELECT * FROM '{t_tbl}'").fetchall():
                    td = dict(tr)
                    type_map[td.get(t_id_col)] = str(td.get(t_key_col) or td.get(t_id_col)).upper()

                m_cols = [r[1] for r in cur.execute(f"PRAGMA table_info('{m_tbl}')").fetchall()]
                m_id_col = find_col(m_cols, ["id", "measurementId", "measurement_id"])
                m_ts_col = find_col(m_cols, ["timestamp", "datetime", "date", "time"])

                v_cols = [r[1] for r in cur.execute(f"PRAGMA table_info('{v_tbl}')").fetchall()]
                v_mid_col = find_col(v_cols, ["measurementId", "measurement_id"])
                v_tid_col = find_col(v_cols, ["typeId", "type_id"])
                v_fval_col = find_col(v_cols, ["floatValue", "float_value", "value"])
                v_ival_col = find_col(v_cols, ["intValue", "int_value"])

                m_rows = cur.execute(f"SELECT * FROM '{m_tbl}' ORDER BY \"{m_ts_col}\" DESC LIMIT 14").fetchall()
                for mr in m_rows:
                    md = dict(mr)
                    mid = md.get(m_id_col)
                    item = {"datum": format_ts(md.get(m_ts_col))}
                    v_rows = cur.execute(f"SELECT * FROM '{v_tbl}' WHERE \"{v_mid_col}\" = ?", (mid,)).fetchall()
                    for vr in v_rows:
                        vd = dict(vr)
                        tkey = type_map.get(vd.get(v_tid_col), "")
                        val = vd.get(v_fval_col) if v_fval_col else None
                        if val is None and v_ival_col:
                            val = vd.get(v_ival_col)
                        if val is not None and val != 0:
                            if any(x in tkey for x in ("WEIGHT", "FAT", "WATER", "MUSCLE", "BONE", "BMI", "LBM", "VISCERAL")):
                                item[tkey.lower()] = round(float(val), 2)
                    if len(item) > 1:
                        results.append(item)
            else:
                conn.close()
                return {"hinweis": f"Unbekanntes DB-Schema. ZIP: {names} | Tabellen: {list(tables.values())}"}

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
            if isinstance(openscale_data, list):
                print(f"✅ openScale Daten geladen ({len(openscale_data)} Messungen aus {os_json.get('filename')}).")
            else:
                print(f"⚠️ openScale Diagnose: {openscale_data}")
        else:
            print(f"⚠️ openScale Hinweis: {os_json}")
            openscale_data = os_json
    except Exception as e:
        print(f"⚠️ Konnte openScale Daten nicht abrufen: {e}")
        openscale_data = {"hinweis": f"Abruf fehlgeschlagen: {e}"}

# 5. Prompt laden und mit allen drei Datenquellen kombinieren
with open("prompt.txt", "r", encoding="utf-8") as f:
    master_prompt = f.read()

full_prompt = (
    f"{master_prompt}\n\n"
    f"Heutiges Datum: {today_str}\n\n"
    f"--- DATENQUELLE 1: GARMIN / INTERVALS.ICU (letzte Tage, neuestes Datum unten) ---\n"
    f"{json.dumps(cleaned_days, ensure_ascii=False, indent=2)}\n\n"
    f"--- DATENQUELLE 2: SLEEP AS ANDROID (letzte 7 Nächte, neueste Nacht oben) ---\n"
    f"{json.dumps(sleep_android_data, ensure_ascii=False, indent=2)}\n\n"
    f"--- DATENQUELLE 3: OPENSCALE WAAGE (letzte 14 Messungen, neueste Messung oben) ---\n"
    f"{json.dumps(openscale_data, ensure_ascii=False, indent=2)}"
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
