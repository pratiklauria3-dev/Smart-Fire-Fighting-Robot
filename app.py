import io
import os
import time
import base64
import threading
import requests
from PIL import Image, ImageDraw
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)

# Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))

# Telegram Bot Credentials (set in Render Environment Variables or replace defaults)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")

# Shared Wi-Fi Bridge State (Pico 2 W <-> Render <-> ESP32-S3 CAM)
bridge_state = {
    "fire_aligned": False,
    "fire_confirmed": False,
    "fire_intensity": 0.0,
    "latest_image": None,
    "sensors": {
        "temp_c": 0.0,
        "smoke_adc": 0,
        "flame_channels": [0, 0, 0, 0, 0],
        "distance_cm": 0.0
    },
    "last_pico_sync": "Waiting for rover...",
    "last_cam_upload": None
}

# Operating mode & manual override state (servo removed)
control_state = {
    "mode": "auto_fire",
    "manual_cmd": "stop",
    "pump_manual": False
}

# Incident history log & single-dispatch Telegram latch
incident_history = []
last_incident_ts = 0.0
telegram_alert_sent = False
latest_frame = None


def now_ist():
    return datetime.now(IST)


def compute_fire_intensity(jpeg_bytes):
    """
    Analyze JPEG frame for warm flame core pixels:
    R > 200, G > 100, B < 140, R > G > B, scaled by 5x and capped at 100.0%.
    """
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    sample = img.resize((160, 120))
    pixels = list(sample.getdata())
    total_pixels = len(pixels)

    flame_pixels = 0
    hot_coords = []
    for idx, (r, g, b) in enumerate(pixels):
        if r > 200 and g > 100 and b < 140 and (r > g > b):
            flame_pixels += 1
            hot_coords.append((idx % 160, idx // 160))

    raw_ratio_pct = (flame_pixels / total_pixels) * 100.0
    intensity = round(min(100.0, raw_ratio_pct * 5.0), 1)
    confirmed = intensity >= 15.0

    if confirmed and hot_coords:
        w, h = img.size
        xs = [c[0] for c in hot_coords]
        ys = [c[1] for c in hot_coords]
        box = [
            int(min(xs) * w / 160),
            int(min(ys) * h / 120),
            int((max(xs) + 1) * w / 160),
            int((max(ys) + 1) * h / 120)
        ]
        draw = ImageDraw.Draw(img)
        draw.rectangle(box, outline=(255, 65, 30), width=4)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=82)
        annotated_bytes = out.getvalue()
    else:
        annotated_bytes = jpeg_bytes

    return intensity, confirmed, annotated_bytes


def _send_telegram_worker(message_text, frame_bytes):
    if not TELEGRAM_BOT_TOKEN or "YOUR_TELEGRAM" in TELEGRAM_BOT_TOKEN:
        return
    if not TELEGRAM_CHAT_ID or "YOUR_TELEGRAM" in TELEGRAM_CHAT_ID:
        return

    try:
        if frame_bytes:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
            requests.post(
                url,
                data={"chat_id": TELEGRAM_CHAT_ID, "caption": message_text, "parse_mode": "Markdown"},
                files={"photo": ("hazard.jpg", frame_bytes, "image/jpeg")},
                timeout=6
            )
        else:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": message_text, "parse_mode": "Markdown"},
                timeout=6
            )
    except Exception as exc:
        print("Telegram alert error:", exc)


def trigger_telegram_alert(trigger, snapshot):
    timestamp = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    s = bridge_state["sensors"]
    msg = (
        f"🚨 *PYRO-1 FIRE ROVER ALERT* 🚨\n"
        f"*Trigger:* {trigger}\n"
        f"*Fire Intensity:* {bridge_state['fire_intensity']:.1f}%\n"
        f"*Temp:* {s.get('temp_c', 0)}°C | *Smoke ADC:* {s.get('smoke_adc', 0)}\n"
        f"*Range:* {s.get('distance_cm', 0)} cm\n"
        f"*Time:* {timestamp}\n"
        f"🔗 [Open Live Dashboard](https://smart-fire-fighting-robot.onrender.com)"
    )
    threading.Thread(target=_send_telegram_worker, args=(msg, snapshot), daemon=True).start()


def log_incident(trigger, send_telegram=True):
    global last_incident_ts, telegram_alert_sent
    now_ts = time.time()
    s = bridge_state["sensors"]

    if now_ts - last_incident_ts >= 5.0:
        last_incident_ts = now_ts
        incident_history.insert(0, {
            "time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "mode": control_state["mode"],
            "gas": s.get("smoke_adc", 0),
            "temperature": round(float(s.get("temp_c", 0.0)), 1),
            "distance": round(float(s.get("distance_cm", 0.0)), 1)
        })
        del incident_history[50:]

    # Dispatch Telegram message ONLY ONCE per fire event until fire clears
    if send_telegram and not telegram_alert_sent:
        telegram_alert_sent = True
        trigger_telegram_alert(trigger, latest_frame)


@app.route("/")
def index():
    return render_template("index.html")


# ==============================================================================
# 1. POST /api/pico-sync (Called by Raspberry Pi Pico 2 W)
# ==============================================================================
@app.route("/api/pico-sync", methods=["POST"])
def api_pico_sync():
    global telegram_alert_sent
    data = request.get_json(silent=True) or {}

    aligned = bool(data.get("fire_aligned", False))
    bridge_state["fire_aligned"] = aligned
    bridge_state["last_pico_sync"] = now_ist().strftime("%H:%M:%S")

    incoming_sensors = data.get("sensors")
    if isinstance(incoming_sensors, dict):
        for key in ("temp_c", "smoke_adc", "flame_channels", "distance_cm"):
            if key in incoming_sensors:
                bridge_state["sensors"][key] = incoming_sensors[key]

    if not aligned:
        bridge_state["fire_confirmed"] = False
        bridge_state["fire_intensity"] = 0.0
        # Re-arm Telegram alert only after the active fire incident has cleared
        telegram_alert_sent = False
    else:
        log_incident("FRONT IR ALIGNED", send_telegram=True)

    spray_pump = bool(bridge_state["fire_aligned"] and bridge_state["fire_confirmed"])

    return jsonify({
        "spray_pump": spray_pump,
        "intensity": bridge_state["fire_intensity"],
        "mode": control_state["mode"],
        "manual_cmd": control_state["manual_cmd"],
        "pump_manual": control_state["pump_manual"]
    })


# ==============================================================================
# 2. GET /api/cam-trigger (Polled every ~800ms by ESP32-S3 CAM)
# ==============================================================================
@app.route("/api/cam-trigger", methods=["GET"])
def api_cam_trigger():
    return jsonify({
        "capture": bool(bridge_state["fire_aligned"])
    })


# ==============================================================================
# 3. POST /api/upload-frame (Called every 2.5s by ESP32-S3 CAM when capture==true)
# ==============================================================================
@app.route("/api/upload-frame", methods=["POST"])
def api_upload_frame():
    global latest_frame
    jpeg_bytes = request.get_data()
    if not jpeg_bytes:
        return jsonify({"error": "Empty JPEG payload"}), 400

    try:
        intensity, confirmed, annotated_bytes = compute_fire_intensity(jpeg_bytes)
    except Exception as exc:
        return jsonify({"error": f"Invalid JPEG image: {exc}"}), 400

    latest_frame = annotated_bytes
    b64_str = base64.b64encode(annotated_bytes).decode("ascii")

    bridge_state["fire_intensity"] = intensity
    bridge_state["fire_confirmed"] = confirmed
    bridge_state["latest_image"] = f"data:image/jpeg;base64,{b64_str}"
    bridge_state["last_cam_upload"] = now_ist().strftime("%H:%M:%S")

    if confirmed:
        # Will send Telegram only if not already sent for this fire event
        log_incident(f"CAM CONFIRMED ({intensity:.1f}%)", send_telegram=True)

    return jsonify({
        "fire_confirmed": confirmed,
        "fire_intensity": intensity
    })


# ==============================================================================
# 4. GET /api/dashboard (Polled every 1.5s by frontend UI)
# ==============================================================================
@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    spray_pump = bool(bridge_state["fire_aligned"] and bridge_state["fire_confirmed"])
    return jsonify({
        "fire_aligned": bridge_state["fire_aligned"],
        "fire_confirmed": bridge_state["fire_confirmed"],
        "fire_intensity": bridge_state["fire_intensity"],
        "spray_pump": spray_pump,
        "latest_image": bridge_state["latest_image"],
        "sensors": bridge_state["sensors"],
        "control": control_state,
        "history": incident_history,
        "last_pico_sync": bridge_state["last_pico_sync"],
        "last_cam_upload": bridge_state["last_cam_upload"]
    })


# ==============================================================================
# MANUAL / MODE CONTROLS & LEGACY COMPATIBILITY ROUTES
# ==============================================================================
@app.route("/set_control", methods=["POST"])
def set_control():
    data = request.get_json(silent=True) or {}

    if "mode" in data and data["mode"] in ("auto_fire", "free_roam", "manual"):
        control_state["mode"] = data["mode"]
        if data["mode"] != "manual":
            control_state["manual_cmd"] = "stop"
            control_state["pump_manual"] = False

    if "manual_cmd" in data and data["manual_cmd"] in ("forward", "backward", "left", "right", "stop"):
        control_state["manual_cmd"] = data["manual_cmd"]

    if "pump_manual" in data:
        control_state["pump_manual"] = bool(data["pump_manual"])

    return jsonify({"status": "ok", "control": control_state})


@app.route("/clear_history", methods=["POST"])
def clear_history():
    incident_history.clear()
    return jsonify({"status": "cleared"})


@app.route("/test_telegram", methods=["GET", "POST"])
def test_telegram():
    trigger_telegram_alert("MANUAL DIAGNOSTIC TEST", latest_frame)
    return jsonify({"status": "dispatched"})


def gen_frames():
    while True:
        if latest_frame:
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" + latest_frame + b"\r\n")
        time.sleep(0.08)


@app.route("/video_feed")
def video_feed():
    if not latest_frame:
        return "", 204
    return Response(gen_frames(), mimetype="multipart/x-mixed-replace; boundary=frame")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
