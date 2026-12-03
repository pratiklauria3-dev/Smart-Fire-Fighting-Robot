import os
import time
import threading
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)

# Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))

# Telegram Bot Credentials (set in Render Environment Variables or replace defaults)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")
TELEGRAM_COOLDOWN_SEC = 15.0

# Latest sensor telemetry from Raspberry Pi Pico W
sensor_data = {
    "distance": 0.0,
    "temperature": 0.0,
    "humidity": 0.0,
    "gas": 0,
    "flame": False,
    "last_updated": "Waiting for rover..."
}

# Bi-directional control state polled by Raspberry Pi Pico W
control_state = {
    "mode": "auto_fire",
    "manual_cmd": "stop",
    "pump_manual": False,
    "servo_angle": 90
}

# Incident history log
incident_history = []
last_incident_ts = 0.0
last_telegram_ts = 0.0

# Optional ESP32-CAM MJPEG frame buffer
latest_frame = None


def now_ist():
    return datetime.now(IST)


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
    msg = (
        f"🚨 *PYRO-1 FIRE ROVER ALERT* 🚨\n"
        f"*Trigger:* {trigger}\n"
        f"*Mode:* `{control_state['mode'].upper()}`\n"
        f"*Gas:* {sensor_data['gas']} PPM\n"
        f"*Temp:* {sensor_data['temperature']:.1f}°C | *Humidity:* {sensor_data['humidity']:.0f}%\n"
        f"*Forward Range:* {sensor_data['distance']:.1f} cm\n"
        f"*Time:* {timestamp}\n"
        f"🔗 [Open Live Dashboard](https://smart-fire-fighting-robot.onrender.com)"
    )
    t = threading.Thread(target=_send_telegram_worker, args=(msg, snapshot), daemon=True)
    t.start()


@app.route("/")
def index():
    return render_template("index.html")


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

    if "servo_angle" in data:
        try:
            angle = int(data["servo_angle"])
            control_state["servo_angle"] = max(20, min(160, angle))
        except (ValueError, TypeError):
            pass

    return jsonify({"status": "ok", "control": control_state})


@app.route("/update_sensors", methods=["POST"])
def update_sensors():
    global last_incident_ts, last_telegram_ts
    data = request.get_json(silent=True) or {}

    sensor_data["distance"] = float(data.get("distance", sensor_data["distance"]))
    sensor_data["temperature"] = float(data.get("temperature", sensor_data["temperature"]))
    sensor_data["humidity"] = float(data.get("humidity", sensor_data["humidity"]))
    sensor_data["gas"] = int(data.get("gas", sensor_data["gas"]))
    sensor_data["flame"] = bool(data.get("flame", False))
    sensor_data["last_updated"] = now_ist().strftime("%H:%M:%S")

    flame_hit = sensor_data["flame"]
    gas_hit = sensor_data["gas"] >= 500
    now_ts = time.time()

    if flame_hit or gas_hit:
        trigger = "IR FLAME + GAS" if (flame_hit and gas_hit) else ("IR FLAME" if flame_hit else "HIGH GAS")

        if now_ts - last_incident_ts >= 5.0:
            last_incident_ts = now_ts
            incident_history.insert(0, {
                "time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                "trigger": trigger,
                "mode": control_state["mode"],
                "gas": sensor_data["gas"],
                "temperature": round(sensor_data["temperature"], 1),
                "distance": round(sensor_data["distance"], 1)
            })
            del incident_history[50:]

        if now_ts - last_telegram_ts >= TELEGRAM_COOLDOWN_SEC:
            last_telegram_ts = now_ts
            trigger_telegram_alert(trigger, latest_frame)

    return jsonify(control_state)


@app.route("/test_telegram", methods=["GET", "POST"])
def test_telegram():
    trigger_telegram_alert("MANUAL DIAGNOSTIC TEST", latest_frame)
    return jsonify({"status": "dispatched"})


@app.route("/get_data", methods=["GET"])
def get_data():
    return jsonify({
        "sensors": sensor_data,
        "control": control_state,
        "history": incident_history
    })


@app.route("/clear_history", methods=["POST"])
def clear_history():
    incident_history.clear()
    return jsonify({"status": "cleared"})


@app.route("/upload_frame", methods=["POST"])
def upload_frame():
    global latest_frame
    if request.data:
        latest_frame = request.data
        return jsonify({"status": "ok"}), 200
    return jsonify({"status": "empty"}), 400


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
