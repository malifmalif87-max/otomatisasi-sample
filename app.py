from flask import Flask, render_template, request, jsonify
import paho.mqtt.client as mqtt
import json
import os
import threading
import time
from datetime import datetime, timezone, timedelta

app = Flask(__name__, template_folder='.')

# Zona Waktu WIB (Asia/Jakarta = UTC+7)
WIB_TZ = timezone(timedelta(hours=7))
STATE_CACHE_FILE = os.path.join(
    "/tmp" if os.path.exists("/tmp") else os.path.dirname(os.path.abspath(__file__)),
    "otomatisasi_sampling_state_cache.json"
)

def get_wib_now():
    return datetime.now(WIB_TZ)

def get_shift_session_keys(dt=None):
    """
    Menghasilkan ID sesi (YYYY-MM-DD) terbaru untuk masing-masing shift:
    - Shift 1: berganti setiap 07:00 WIB -> (dt - 7 jam)
    - Shift 2: berganti setiap 15:00 WIB -> (dt - 15 jam)
    - Shift 3: berganti setiap 23:00 WIB -> (dt - 23 jam)
    Dengan ini, setiap kartu shift HANYA ter-reset tepat saat jadwal shift tersebut dimulai lagi,
    sehingga hasil shift sebelumnya tetap bisa dilihat oleh operator/QC.
    """
    if dt is None:
        dt = get_wib_now()
    return {
        "Shift 1": (dt - timedelta(hours=7)).strftime("%Y-%m-%d"),
        "Shift 2": (dt - timedelta(hours=15)).strftime("%Y-%m-%d"),
        "Shift 3": (dt - timedelta(hours=23)).strftime("%Y-%m-%d"),
    }

def get_operational_day_key(dt=None):
    if dt is None:
        dt = get_wib_now()
    return (dt - timedelta(hours=7)).strftime("%Y-%m-%d")

def get_current_shift_info(dt=None):
    """
    Menentukan Shift kerja berdasarkan jam WIB (Asia/Jakarta):
    - Shift 1: 07:00 - 15:00 (07:00:00 s/d 14:59:59)
    - Shift 2: 15:00 - 23:00 (15:00:00 s/d 22:59:59)
    - Shift 3: 23:00 - 07:00 (23:00:00 s/d 06:59:59, lintas hari)
    """
    if dt is None:
        dt = get_wib_now()
    hour = dt.hour
    if 7 <= hour < 15:
        return "Shift 1", "07:00 - 15:00 WIB"
    elif 15 <= hour < 23:
        return "Shift 2", "15:00 - 23:00 WIB"
    else:
        return "Shift 3", "23:00 - 07:00 WIB"

def create_empty_shifts():
    return {
        "Shift 1": {"berhasil": 0, "gagal": 0, "jam": "07:00 - 15:00 WIB"},
        "Shift 2": {"berhasil": 0, "gagal": 0, "jam": "15:00 - 23:00 WIB"},
        "Shift 3": {"berhasil": 0, "gagal": 0, "jam": "23:00 - 07:00 WIB"}
    }

_init_shift, _init_jam = get_current_shift_info()
_init_op_day = get_operational_day_key()
_init_shift_sessions = get_shift_session_keys()

# Variabel Global untuk menyimpan state data dashboard secara real-time
data_state = {
    "berhasil": 0,
    "gagal": 0,
    "gagal_beruntun": 0,
    "batas_alarm": 2,
    "status": "STANDBY — MENUNGGU KELIPATAN 100",
    "koneksi_mqtt": False,
    "esp_online": False,
    "operational_day": _init_op_day,
    "shift_sessions": _init_shift_sessions,
    "shift_aktif": _init_shift,
    "jam_shift_aktif": _init_jam,
    "shifts": create_empty_shifts(),
    "logs": []  # Menyimpan histori aktivitas sampling
}

# Lock untuk memastikan pembaruan state global aman antar-thread (thread-safe)
state_lock = threading.Lock()
MAX_LOGS = 100
DEFAULT_BATAS_GAGAL_ALARM = 2

def get_alarm_limit():
    try:
        val = int(data_state.get("batas_alarm", DEFAULT_BATAS_GAGAL_ALARM))
        return max(1, min(99, val))
    except Exception:
        return DEFAULT_BATAS_GAGAL_ALARM

# Timestamp terakhir kali ESP32 mengirim data/pesan
last_esp_activity = 0
last_esp_shift_sync = 0
esp_uses_heartbeat = False

# Menyimpan nilai counter mentah terakhir dari ESP32 untuk mendeteksi perubahan sinyal sensor nyata
last_raw_berhasil = None
last_raw_gagal = None

def sync_totals_from_shifts():
    """
    4 KPI utama (berhasil & gagal) HANYA menjumlahkan shift yang termasuk HARI OPERASIONAL HARI INI
    (mulai 07:00 WIB hari ini), sehingga tepat pukul 07:00 WIB 4 KPI atas otomatis reset ke 0,
    sementara kartu Shift 2 & Shift 3 sebelumnya tetap bisa dilihat sampai jadwal shiftnya mulai lagi.
    """
    op_day = data_state.get("operational_day") or get_operational_day_key()
    sessions = data_state.get("shift_sessions") or get_shift_session_keys()
    data_state["berhasil"] = sum(
        int(data_state["shifts"][s]["berhasil"])
        for s in ("Shift 1", "Shift 2", "Shift 3")
        if sessions.get(s) == op_day
    )
    data_state["gagal"] = sum(
        int(data_state["shifts"][s]["gagal"])
        for s in ("Shift 1", "Shift 2", "Shift 3")
        if sessions.get(s) == op_day
    )

def save_state_cache():
    """Simpan state ke file cache lokal/tmp agar tidak mudah hilang antar-request."""
    try:
        sync_totals_from_shifts()
        cache_payload = {
            "cache_version": 3,
            "operational_day": data_state["operational_day"],
            "shift_sessions": data_state["shift_sessions"],
            "berhasil": data_state["berhasil"],
            "gagal": data_state["gagal"],
            "gagal_beruntun": data_state["gagal_beruntun"],
            "batas_alarm": get_alarm_limit(),
            "status": data_state["status"],
            "shifts": data_state["shifts"],
            "logs": data_state["logs"][:MAX_LOGS]
        }
        with open(STATE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache_payload, f, ensure_ascii=False)
    except Exception:
        pass

def check_and_apply_daily_reset(now_wib=None):
    """
    Auto-reset per-shift tepat saat jadwal shift tersebut mulai lagi:
    - 07:00 WIB -> reset HANYA Shift 1 (Shift 2 & Shift 3 tetap tersimpan agar bisa dilihat)
    - 15:00 WIB -> reset HANYA Shift 2 (Shift 1 & Shift 3 tetap tersimpan agar bisa dilihat)
    - 23:00 WIB -> reset HANYA Shift 3 (Shift 1 & Shift 2 tetap tersimpan agar bisa dilihat)
    """
    global last_raw_berhasil, last_raw_gagal, last_esp_shift_sync
    if now_wib is None:
        now_wib = get_wib_now()

    current_sessions = get_shift_session_keys(now_wib)
    stored_sessions = data_state.get("shift_sessions") or {}
    reset_shifts = []

    for s_key in ("Shift 1", "Shift 2", "Shift 3"):
        if stored_sessions.get(s_key) != current_sessions[s_key]:
            data_state["shifts"][s_key]["berhasil"] = 0
            data_state["shifts"][s_key]["gagal"] = 0
            reset_shifts.append(s_key)

    if reset_shifts:
        shift_aktif, jam_shift = get_current_shift_info(now_wib)
        data_state["operational_day"] = get_operational_day_key(now_wib)
        data_state["shift_sessions"] = current_sessions
        data_state["shift_aktif"] = shift_aktif
        data_state["jam_shift_aktif"] = jam_shift
        data_state["logs"] = [
            item for item in data_state["logs"]
            if (item.get("shift") or "Shift 1") not in reset_shifts
        ]
        if shift_aktif in reset_shifts:
            data_state["gagal_beruntun"] = 0
            data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
            last_raw_berhasil = 0
            last_raw_gagal = 0
            last_esp_shift_sync = 0
        sync_totals_from_shifts()
        save_state_cache()
        print(f"[SHIFT AUTO-RESET] Reset {', '.join(reset_shifts)} pada pergantian jadwal shift (shift lain tetap dipertahankan).")
        return True
    return False

def load_state_cache():
    """Muat state dari file cache dan reset hanya shift yang sudah berganti jadwal."""
    try:
        now_wib = get_wib_now()
        current_sessions = get_shift_session_keys(now_wib)
        current_day = get_operational_day_key(now_wib)
        if os.path.exists(STATE_CACHE_FILE):
            with open(STATE_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict):
                cached_sessions = cached.get("shift_sessions")
                if not isinstance(cached_sessions, dict):
                    cached_sessions = dict(current_sessions)

                data_state["operational_day"] = current_day
                data_state["shift_sessions"] = dict(current_sessions)
                data_state["gagal_beruntun"] = int(cached.get("gagal_beruntun", 0))
                if "batas_alarm" in cached:
                    data_state["batas_alarm"] = max(1, min(99, int(cached.get("batas_alarm", DEFAULT_BATAS_GAGAL_ALARM))))
                data_state["status"] = str(cached.get("status", data_state["status"]))

                expired_shifts = []
                if isinstance(cached.get("shifts"), dict):
                    for s_key in ("Shift 1", "Shift 2", "Shift 3"):
                        if cached_sessions.get(s_key) == current_sessions[s_key]:
                            if s_key in cached["shifts"] and isinstance(cached["shifts"][s_key], dict):
                                data_state["shifts"][s_key]["berhasil"] = int(cached["shifts"][s_key].get("berhasil", 0))
                                data_state["shifts"][s_key]["gagal"] = int(cached["shifts"][s_key].get("gagal", 0))
                        else:
                            data_state["shifts"][s_key]["berhasil"] = 0
                            data_state["shifts"][s_key]["gagal"] = 0
                            expired_shifts.append(s_key)

                if isinstance(cached.get("logs"), list):
                    data_state["logs"] = [
                        item for item in cached["logs"][:MAX_LOGS]
                        if (item.get("shift") or "Shift 1") not in expired_shifts
                    ]

                sync_totals_from_shifts()
                if expired_shifts or cached.get("cache_version") != 3:
                    save_state_cache()
    except Exception:
        pass

load_state_cache()

# ================= KONFIGURASI HIVEMQ =================
MQTT_BROKER_ID = os.environ.get("MQTT_BROKER_ID", "311c949a8e4d44afb405b9efa6f0a4e4")
MQTT_BROKER = os.environ.get("MQTT_HOST", f"{MQTT_BROKER_ID}.s1.eu.hivemq.cloud")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_WS_PORT = int(os.environ.get("MQTT_WS_PORT", "8884"))
MQTT_WS_URL = os.environ.get("MQTT_WS_URL", f"wss://{MQTT_BROKER}:{MQTT_WS_PORT}/mqtt")
MQTT_USER = os.environ.get("MQTT_USERNAME", "otomatisasi_sampling")
MQTT_PASS = os.environ.get("MQTT_PASSWORD", "sampling123")
MQTT_TOPIC = os.environ.get("MQTT_TOPIC", "otomatisasi_sampling/qc/sampling")
MQTT_CMD_TOPIC = os.environ.get("MQTT_CMD_TOPIC", "otomatisasi_sampling/qc/cmd")
MQTT_STATUS_TOPIC = os.environ.get("MQTT_STATUS_TOPIC", "otomatisasi_sampling/qc/status")

# Alias kompatibilitas topik (jika ESP32 masih memakai prefix lama otomatis_sampling/qc/*)
MQTT_TOPIC_ALIASES = tuple(dict.fromkeys([MQTT_TOPIC, "otomatis_sampling/qc/sampling"]))
MQTT_CMD_TOPIC_ALIASES = tuple(dict.fromkeys([MQTT_CMD_TOPIC, "otomatis_sampling/qc/cmd"]))
MQTT_STATUS_TOPIC_ALIASES = tuple(dict.fromkeys([MQTT_STATUS_TOPIC, "otomatis_sampling/qc/status"]))

SHIFT_HOURS_MAP = {
    "Shift 1": "07:00 - 15:00 WIB",
    "Shift 2": "15:00 - 23:00 WIB",
    "Shift 3": "23:00 - 07:00 WIB",
}

def normalize_shift_info(raw_shift, fallback_dt=None):
    if raw_shift is not None:
        text = str(raw_shift).strip().upper()
        if text in ("SHIFT 1", "SHIFT1", "1"):
            return "Shift 1", SHIFT_HOURS_MAP["Shift 1"]
        if text in ("SHIFT 2", "SHIFT2", "2"):
            return "Shift 2", SHIFT_HOURS_MAP["Shift 2"]
        if text in ("SHIFT 3", "SHIFT3", "3"):
            return "Shift 3", SHIFT_HOURS_MAP["Shift 3"]
    return get_current_shift_info(fallback_dt)

def publish_mqtt_command(command):
    """Kirim perintah kontrol dua arah (MUTE / RESET) ke ESP32 via topik MQTT cmd."""
    sent = False
    try:
        for topic in MQTT_CMD_TOPIC_ALIASES:
            info = mqtt_client.publish(topic, command)
            if info.rc == mqtt.MQTT_ERR_SUCCESS:
                sent = True
        print(f"[MQTT CMD] Perintah '{command}' dikirim ke {', '.join(MQTT_CMD_TOPIC_ALIASES)}")
    except Exception as e:
        print(f"[MQTT CMD ERROR] Gagal mengirim '{command}': {e}")
    return sent

# ================= CALLBACK MQTT =================
def on_connect(client, userdata, flags, rc):
    with state_lock:
        if rc == 0:
            print("[MQTT] Berhasil terhubung ke HiveMQ Cloud!")
            data_state["koneksi_mqtt"] = True
            for topic in MQTT_TOPIC_ALIASES:
                client.subscribe(topic)
            for topic in MQTT_STATUS_TOPIC_ALIASES:
                client.subscribe(topic)
        else:
            print(f"[MQTT] Gagal terhubung. Kode RC: {rc}")
            data_state["koneksi_mqtt"] = False

def on_disconnect(client, userdata, rc):
    print(f"[MQTT] Terputus dari HiveMQ Cloud (RC: {rc})")
    with state_lock:
        data_state["koneksi_mqtt"] = False
        data_state["esp_online"] = False

def on_message(client, userdata, msg):
    global last_esp_activity, last_esp_shift_sync, esp_uses_heartbeat, last_raw_berhasil, last_raw_gagal
    raw_text = msg.payload.decode(errors="ignore").strip()

    # 1. Jika pesan masuk dari topik status/heartbeat khusus (MQTT_STATUS_TOPIC)
    if msg.topic in MQTT_STATUS_TOPIC_ALIASES:
        with state_lock:
            if raw_text.upper() in ["OFFLINE", "0", "DISCONNECTED"]:
                last_esp_activity = 0
                data_state["esp_online"] = False
                print("[MQTT STATUS] ESP32 terputus (OFFLINE via Last Will / Status).")
            else:
                last_esp_activity = time.time()
                data_state["esp_online"] = True
        return

    # 2. Jika pesan retained dari broker saat baru start, tandai ONLINE & sinkronkan baseline awal tanpa menambah log baru
    if msg.retain:
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict):
                with state_lock:
                    check_and_apply_daily_reset()
                    last_esp_activity = time.time()
                    data_state["esp_online"] = True
                    s_name, s_jam = normalize_shift_info(payload.get("shift"))
                    if "shift" in payload:
                        data_state["shift_aktif"] = s_name
                        data_state["jam_shift_aktif"] = s_jam
                    if "berhasil" in payload and last_raw_berhasil is None:
                        last_raw_berhasil = int(payload["berhasil"])
                        if data_state["berhasil"] == 0 and data_state["shifts"][s_name]["berhasil"] == 0:
                            data_state["shifts"][s_name]["berhasil"] = last_raw_berhasil
                    if "gagal" in payload and last_raw_gagal is None:
                        last_raw_gagal = int(payload["gagal"])
                        if data_state["gagal"] == 0 and data_state["shifts"][s_name]["gagal"] == 0:
                            data_state["shifts"][s_name]["gagal"] = last_raw_gagal
                    if "gagal_beruntun" in payload:
                        data_state["gagal_beruntun"] = int(payload["gagal_beruntun"])
                    sync_totals_from_shifts()
        except Exception:
            pass
        print("[MQTT] Pesan retained diterima (log lama diabaikan).")
        return

    # Setiap kali ada pesan masuk non-retained pada topik ESP32, tandai ESP32 ONLINE
    with state_lock:
        last_esp_activity = time.time()
        data_state["esp_online"] = True

    # Jika hanya pesan teks ping/heartbeat/offline singkat non-JSON
    upper_raw = raw_text.upper()
    if upper_raw in ["PING", "HEARTBEAT", "ONLINE"]:
        with state_lock:
            esp_uses_heartbeat = True
        return
    if upper_raw in ["OFFLINE", "DISCONNECTED"]:
        with state_lock:
            last_esp_activity = 0
            data_state["esp_online"] = False
        return

    print(f"[MQTT DITERIMA] Topic: {msg.topic} | Pesan: {raw_text}")
    try:
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            return

        with state_lock:
            now_wib = get_wib_now()
            check_and_apply_daily_reset(now_wib)

            in_berhasil = int(payload["berhasil"]) if "berhasil" in payload else None
            in_gagal = int(payload["gagal"]) if "gagal" in payload else None
            if "batas_alarm" in payload:
                try:
                    data_state["batas_alarm"] = max(1, min(99, int(payload["batas_alarm"])))
                except Exception:
                    pass

            # 3. Jika paket adalah heartbeat, sinkronkan counter shift aktif jika web/server sempat tertinggal
            is_heartbeat = (
                payload.get("heartbeat") is True
                or payload.get("heartbeat") in (1, "true", "True", "1")
                or str(payload.get("type", "")).lower() == "heartbeat"
                or str(payload.get("status", "")).upper() in ["HEARTBEAT", "PING", "ONLINE"]
            )
            if is_heartbeat:
                esp_uses_heartbeat = True
                hb_shift, hb_jam = normalize_shift_info(payload.get("shift"), now_wib)
                if payload.get("shift") is not None and str(payload.get("shift")).strip():
                    data_state["shift_aktif"] = hb_shift
                    data_state["jam_shift_aktif"] = hb_jam
                    last_esp_shift_sync = time.time()

                synced_hb = False
                if in_berhasil is not None:
                    last_raw_berhasil = in_berhasil
                    if in_berhasil > int(data_state["shifts"][hb_shift]["berhasil"]):
                        data_state["shifts"][hb_shift]["berhasil"] = in_berhasil
                        synced_hb = True
                if in_gagal is not None:
                    last_raw_gagal = in_gagal
                    if in_gagal > int(data_state["shifts"][hb_shift]["gagal"]):
                        data_state["shifts"][hb_shift]["gagal"] = in_gagal
                        synced_hb = True
                if "gagal_beruntun" in payload:
                    hb_streak = int(payload["gagal_beruntun"])
                    if hb_streak != data_state["gagal_beruntun"]:
                        data_state["gagal_beruntun"] = hb_streak
                        synced_hb = True

                if synced_hb:
                    sync_totals_from_shifts()
                    if data_state["gagal_beruntun"] >= get_alarm_limit():
                        data_state["status"] = f"ALARM 24V AKTIF: {data_state['gagal_beruntun']}x GAGAL BERTURUT-TURUT — CORONG MACET!"
                    save_state_cache()
                return

            waktu_sekarang = now_wib.strftime("%H:%M:%S")
            shift_aktif, jam_shift = normalize_shift_info(payload.get("shift"), now_wib)
            data_state["shift_aktif"] = shift_aktif
            data_state["jam_shift_aktif"] = jam_shift
            if payload.get("shift") is not None and str(payload.get("shift")).strip():
                last_esp_shift_sync = time.time()

            raw_status = str(payload.get("status", "")).strip()
            upper_status = raw_status.upper()

            # 4a. Saat menerima status MUTE dari ESP32 (tombol fisik atau konfirmasi perintah web), matikan alarm tanpa menghapus data
            if "MUTE" in upper_status:
                data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
                data_state["gagal_beruntun"] = 0
                if in_berhasil is not None:
                    last_raw_berhasil = in_berhasil
                if in_gagal is not None:
                    last_raw_gagal = in_gagal
                sync_totals_from_shifts()
                save_state_cache()
                print("[MQTT MUTE] Alarm 24V dimatikan (MUTE), counter & log tetap tersimpan.")
                return

            # 4b. Saat menerima status RESET dari ESP32 (RESET MANUAL / AUTO RESET SHIFT), reset baseline ESP32 tanpa menghapus rekap shift harian
            if "RESET" in upper_status:
                data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
                data_state["gagal_beruntun"] = 0
                if in_berhasil is not None:
                    last_raw_berhasil = in_berhasil
                if in_gagal is not None:
                    last_raw_gagal = in_gagal
                sync_totals_from_shifts()
                save_state_cache()
                print(f"[MQTT RESET] Status '{raw_status}' diterima, kembali STANDBY (rekap 3 shift harian tetap utuh).")
                return

            # 4c. Sinkronisasi otomatis data yang sempat tercatat saat ESP32 offline
            if "SYNC" in upper_status:
                cur_b = in_berhasil if in_berhasil is not None else (last_raw_berhasil or 0)
                cur_g = in_gagal if in_gagal is not None else (last_raw_gagal or 0)
                if last_raw_berhasil is None:
                    sync_db = max(0, cur_b - int(data_state["shifts"][shift_aktif]["berhasil"]))
                    sync_dg = max(0, cur_g - int(data_state["shifts"][shift_aktif]["gagal"]))
                else:
                    sync_db = max(0, cur_b - last_raw_berhasil)
                    sync_dg = max(0, cur_g - (last_raw_gagal or 0))

                last_raw_berhasil = cur_b
                last_raw_gagal = cur_g
                if "gagal_beruntun" in payload:
                    data_state["gagal_beruntun"] = int(payload["gagal_beruntun"])

                if sync_db > 0:
                    data_state["shifts"][shift_aktif]["berhasil"] += sync_db
                if sync_dg > 0:
                    data_state["shifts"][shift_aktif]["gagal"] += sync_dg
                sync_totals_from_shifts()

                if sync_db > 0 or sync_dg > 0:
                    cycle_num = data_state["berhasil"] + data_state["gagal"]
                    siklus_label = f"#{cycle_num} ({cycle_num * 100} Karung)"
                    parts = []
                    if sync_db > 0:
                        parts.append(f"+{sync_db} Berhasil")
                    if sync_dg > 0:
                        parts.append(f"+{sync_dg} Gagal")
                    summary = ", ".join(parts)
                    data_state["logs"].insert(0, {
                        "waktu": waktu_sekarang,
                        "shift": shift_aktif,
                        "siklus": siklus_label,
                        "respon": f"Sync Offline ({summary})",
                        "status": "GAGAL / MACET" if (sync_dg > 0 and sync_db == 0) else "BERHASIL"
                    })
                    if len(data_state["logs"]) > MAX_LOGS:
                        data_state["logs"] = data_state["logs"][:MAX_LOGS]
                    print(f"[MQTT SYNC OFFLINE] [{shift_aktif}] {summary}")

                if data_state["gagal_beruntun"] >= get_alarm_limit():
                    data_state["status"] = f"ALARM 24V AKTIF: {data_state['gagal_beruntun']}x GAGAL BERTURUT-TURUT — CORONG MACET!"
                else:
                    data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"

                save_state_cache()
                return

            # 4d. Konfirmasi perubahan batas gagal alarm dari ESP32 (PB GPIO 33 / Web)
            if "BATAS" in upper_status or "LIMIT" in upper_status:
                if data_state["gagal_beruntun"] < get_alarm_limit():
                    data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
                save_state_cache()
                print(f"[MQTT SETTING] Batas gagal alarm disinkronkan: {get_alarm_limit()}x")
                return

            # 4e. Sinyal trigger mulai validasi 3.0s dari ESP32 -> sinkronkan counter jika sempat tertinggal & status real-time
            if "VALIDASI" in upper_status or "TRIGGER" in upper_status:
                caught_up = False
                if in_berhasil is not None:
                    last_raw_berhasil = in_berhasil
                    if in_berhasil > int(data_state["shifts"][shift_aktif]["berhasil"]):
                        data_state["shifts"][shift_aktif]["berhasil"] = in_berhasil
                        caught_up = True
                if in_gagal is not None:
                    last_raw_gagal = in_gagal
                    if in_gagal > int(data_state["shifts"][shift_aktif]["gagal"]):
                        data_state["shifts"][shift_aktif]["gagal"] = in_gagal
                        caught_up = True
                if caught_up:
                    sync_totals_from_shifts()
                    save_state_cache()
                data_state["status"] = "VALIDASI SENSOR PROXIMITY (3.0s)..."
                return

            # Jika ESP32 mengirim status STANDBY biasa, jangan reset gagal_beruntun yang sudah tercatat
            if upper_status in ["STANDBY", "STANDBY — MENUNGGU KELIPATAN 100"]:
                if data_state["gagal_beruntun"] < get_alarm_limit():
                    data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
                return

            is_success_event = (
                upper_status in ["SAMPLE TERDETEKSI", "OK", "BERHASIL", "SAMPLE TERDETEKSI — OK!"]
                or "TERDETEKSI" in upper_status
                or "BERHASIL" in upper_status
            )
            is_fail_event = (
                upper_status in ["GAGAL", "MACET", "TIMEOUT", "GAGAL / MACET"]
                or "GAGAL" in upper_status
                or "MACET" in upper_status
                or "TIMEOUT" in upper_status
                or "ALARM" in upper_status
            )

            # Hitung delta perubahan counter mentah dari ESP32 (counter shift aktif di ESP32)
            should_log = False
            delta_b = 0
            delta_g = 0

            if in_berhasil is not None or in_gagal is not None:
                cur_b = in_berhasil if in_berhasil is not None else (last_raw_berhasil or 0)
                cur_g = in_gagal if in_gagal is not None else (last_raw_gagal or 0)
                cur_shift_b = int(data_state["shifts"][shift_aktif]["berhasil"])
                cur_shift_g = int(data_state["shifts"][shift_aktif]["gagal"])

                if last_raw_berhasil is None:
                    should_log = (cur_b + cur_g) > 0
                    delta_b = max(1, cur_b - cur_shift_b) if (is_success_event and should_log) else max(0, cur_b - cur_shift_b)
                    delta_g = max(1, cur_g - cur_shift_g) if (is_fail_event and should_log) else max(0, cur_g - cur_shift_g)
                else:
                    if cur_b != last_raw_berhasil or cur_g != (last_raw_gagal or 0):
                        should_log = (cur_b + cur_g) > 0
                        if cur_b > last_raw_berhasil:
                            delta_b = cur_b - last_raw_berhasil
                        elif is_success_event and should_log:
                            delta_b = 1
                        if cur_g > (last_raw_gagal or 0):
                            delta_g = cur_g - (last_raw_gagal or 0)
                        elif is_fail_event and should_log:
                            delta_g = 1

                # Jika server/web sempat mati atau tertinggal dari ESP32, otomatis kejar angka ESP32
                if cur_b > cur_shift_b + delta_b:
                    delta_b = cur_b - cur_shift_b
                if cur_g > cur_shift_g + delta_g:
                    delta_g = cur_g - cur_shift_g

                last_raw_berhasil = cur_b
                last_raw_gagal = cur_g
            else:
                if is_success_event:
                    should_log = True
                    delta_b = 1
                elif is_fail_event:
                    should_log = True
                    delta_g = 1

            # 5. Update statistik shift aktif, hitung ulang total gabungan 3 shift, & catat satu entri log
            if is_success_event:
                data_state["status"] = "SAMPLE TERDETEKSI — OK!"
                data_state["gagal_beruntun"] = 0
                if should_log:
                    data_state["shifts"][shift_aktif]["berhasil"] += max(1, delta_b)
                    if delta_g > 0:
                        data_state["shifts"][shift_aktif]["gagal"] += delta_g
                    sync_totals_from_shifts()
                    cycle_num = data_state["berhasil"] + data_state["gagal"]
                    siklus_label = f"#{cycle_num} ({cycle_num * 100} Karung)"
                    print(f"[MQTT LOG BARU] [{shift_aktif}] Sensor mendeteksi sampel -> Siklus {siklus_label} BERHASIL")
                    durasi_ms = payload.get("durasi_ms")
                    respon_teks = (
                        f"{float(durasi_ms) / 1000.0:.2f} detik (Terdeteksi ESP32)"
                        if isinstance(durasi_ms, (int, float)) and durasi_ms > 0
                        else "Terdeteksi ESP32"
                    )
                    data_state["logs"].insert(0, {
                        "waktu": waktu_sekarang,
                        "shift": shift_aktif,
                        "siklus": siklus_label,
                        "respon": respon_teks,
                        "status": "BERHASIL"
                    })
            elif is_fail_event:
                if "gagal_beruntun" in payload:
                    data_state["gagal_beruntun"] = int(payload["gagal_beruntun"])
                elif should_log:
                    data_state["gagal_beruntun"] += 1

                limit_now = get_alarm_limit()
                if data_state["gagal_beruntun"] >= limit_now:
                    data_state["status"] = f"ALARM 24V AKTIF: {data_state['gagal_beruntun']}x GAGAL BERTURUT-TURUT — CORONG MACET!"
                else:
                    data_state["status"] = f"GAGAL ({data_state['gagal_beruntun']}/{limit_now}) — TIMEOUT 3.0s"

                if should_log:
                    if delta_b > 0:
                        data_state["shifts"][shift_aktif]["berhasil"] += delta_b
                    data_state["shifts"][shift_aktif]["gagal"] += max(1, delta_g)
                    sync_totals_from_shifts()
                    cycle_num = data_state["berhasil"] + data_state["gagal"]
                    siklus_label = f"#{cycle_num} ({cycle_num * 100} Karung)"
                    print(f"[MQTT LOG BARU] [{shift_aktif}] Timeout sensor -> Siklus {siklus_label} GAGAL / MACET (Beruntun: {data_state['gagal_beruntun']}/{limit_now})")
                    data_state["logs"].insert(0, {
                        "waktu": waktu_sekarang,
                        "shift": shift_aktif,
                        "siklus": siklus_label,
                        "respon": f"Timeout (>3.0s) — Gagal Beruntun {data_state['gagal_beruntun']}/{limit_now}",
                        "status": "GAGAL / MACET"
                    })
            elif raw_status:
                data_state["status"] = raw_status
                if "gagal_beruntun" in payload:
                    data_state["gagal_beruntun"] = int(payload["gagal_beruntun"])

            sync_totals_from_shifts()

            # Batasi panjang logs maksimal 100 item terbaru
            if len(data_state["logs"]) > MAX_LOGS:
                data_state["logs"] = data_state["logs"][:MAX_LOGS]

            save_state_cache()

    except Exception as e:
        print(f"Error parsing JSON dari MQTT: {e}")

# Background thread untuk mengecek timeout ESP32 & auto-reset harian 07:00 WIB
def check_esp_timeout():
    global data_state, last_esp_activity, esp_uses_heartbeat
    while True:
        time.sleep(2)
        with state_lock:
            check_and_apply_daily_reset()
            if not last_esp_shift_sync or (time.time() - last_esp_shift_sync) > 60:
                shift_aktif, jam_shift = get_current_shift_info()
                data_state["shift_aktif"] = shift_aktif
                data_state["jam_shift_aktif"] = jam_shift
            if esp_uses_heartbeat and last_esp_activity > 0 and (time.time() - last_esp_activity) > 15:
                data_state["esp_online"] = False

timeout_thread = threading.Thread(target=check_esp_timeout)
timeout_thread.daemon = True
timeout_thread.start()

# Inisialisasi MQTT Client
mqtt_client = mqtt.Client()
mqtt_client.tls_set()  # Wajib untuk HiveMQ Cloud
mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
mqtt_client.on_connect = on_connect
mqtt_client.on_disconnect = on_disconnect
mqtt_client.on_message = on_message

# Jalankan MQTT di thread terpisah agar tidak memblokir Flask
def start_mqtt():
    try:
        mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)
        mqtt_client.loop_forever()
    except Exception as e:
        print(f"[MQTT Thread Error]: {e}")

mqtt_thread = threading.Thread(target=start_mqtt)
mqtt_thread.daemon = True
mqtt_thread.start()


# ================= ROUTING FLASK (WEB) =================
@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/data')
def get_data():
    # Mengembalikan status data termasuk shift aktif & rekap 3 shift terkini
    with state_lock:
        check_and_apply_daily_reset()
        sync_totals_from_shifts()
        if not last_esp_shift_sync or (time.time() - last_esp_shift_sync) > 60:
            shift_aktif, jam_shift = get_current_shift_info()
            data_state["shift_aktif"] = shift_aktif
            data_state["jam_shift_aktif"] = jam_shift
        return jsonify(data_state)

@app.route('/api/update', methods=['POST'])
def update_data():
    data = request.get_json()
    with state_lock:
        check_and_apply_daily_reset()
        shift_aktif, jam_shift = get_current_shift_info()
        data_state["shift_aktif"] = shift_aktif
        data_state["jam_shift_aktif"] = jam_shift

        if data:
            prev_b = data_state["berhasil"]
            prev_g = data_state["gagal"]
            new_b = int(data.get("berhasil", prev_b))
            new_g = int(data.get("gagal", prev_g))

            if "gagal_beruntun" in data:
                data_state["gagal_beruntun"] = int(data["gagal_beruntun"])
            if "status" in data:
                data_state["status"] = data.get("status")

            if "shifts" in data and isinstance(data["shifts"], dict):
                for s_key in ["Shift 1", "Shift 2", "Shift 3"]:
                    if s_key in data["shifts"] and isinstance(data["shifts"][s_key], dict):
                        data_state["shifts"][s_key]["berhasil"] = int(data["shifts"][s_key].get("berhasil", 0))
                        data_state["shifts"][s_key]["gagal"] = int(data["shifts"][s_key].get("gagal", 0))
            else:
                if new_b > prev_b:
                    data_state["shifts"][shift_aktif]["berhasil"] += (new_b - prev_b)
                if new_g > prev_g:
                    data_state["shifts"][shift_aktif]["gagal"] += (new_g - prev_g)

            sync_totals_from_shifts()

            if "logs" in data and isinstance(data["logs"], list):
                for item in data["logs"]:
                    if isinstance(item, dict) and "shift" not in item:
                        item["shift"] = shift_aktif
                data_state["logs"] = data["logs"][:MAX_LOGS]

            save_state_cache()
        return jsonify({"status": "success", "data": data_state})

@app.route('/api/set_limit', methods=['POST'])
def set_limit():
    data = request.get_json(silent=True) or {}
    try:
        new_limit = max(1, min(99, int(data.get("batas_alarm", DEFAULT_BATAS_GAGAL_ALARM))))
    except Exception:
        return jsonify({"status": "error", "message": "Nilai batas_alarm harus berupa angka 1-99"}), 400

    with state_lock:
        data_state["batas_alarm"] = new_limit
        if data_state["gagal_beruntun"] < new_limit:
            data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
        save_state_cache()
    mqtt_sent = publish_mqtt_command(f"SET_LIMIT:{new_limit}")
    return jsonify({"status": "limit_updated", "batas_alarm": new_limit, "mqtt_cmd_sent": mqtt_sent, "data": data_state})

@app.route('/api/ack_alarm', methods=['POST'])
def ack_alarm():
    # Matikan status alarm & reset hitungan gagal_beruntun TANPA menghapus counter berhasil/gagal maupun logs
    with state_lock:
        data_state["gagal_beruntun"] = 0
        data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
        save_state_cache()
    mqtt_sent = publish_mqtt_command("MUTE")
    return jsonify({"status": "alarm_acknowledged", "mqtt_cmd_sent": mqtt_sent, "data": data_state})

@app.route('/api/reset', methods=['POST'])
def reset_data():
    global last_raw_berhasil, last_raw_gagal
    with state_lock:
        shift_aktif, jam_shift = get_current_shift_info()
        data_state["berhasil"] = 0
        data_state["gagal"] = 0
        data_state["gagal_beruntun"] = 0
        data_state["status"] = "STANDBY — MENUNGGU KELIPATAN 100"
        data_state["shift_aktif"] = shift_aktif
        data_state["jam_shift_aktif"] = jam_shift
        data_state["shifts"] = create_empty_shifts()
        data_state["logs"] = []
        last_raw_berhasil = 0
        last_raw_gagal = 0
        save_state_cache()
    mqtt_sent = publish_mqtt_command("RESET")
    return jsonify({"status": "reset", "mqtt_cmd_sent": mqtt_sent, "data": data_state})

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=False)
