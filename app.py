import os
import time
import threading
import requests
from datetime import datetime
from flask import Flask, render_template, Response, request, jsonify

app = Flask(__name__)

# --- TELEGRAM CONFIGURATION ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# --- SHARED STATE ---
latest_frame = None
frame_lock = threading.Lock()

sensor_data = {
    "distance": 0.0,
    "temperature": 0.0,
    "humidity": 0.0,
    "gas": 0,
    "flame": False,
    "last_updated": "Waiting for rover..."
}

# Operating Modes: "auto_fire" | "free_roam" | "manual"
rover_control = {
    "mode": "auto_fire",
    "manual_cmd": "stop",
    "pump_manual": False,
    "servo_angle": 90
}

# Incident History Log (stores up to 25 recent fire/gas events)
incident_history = []
alert_sent_for_current_fire = False

SNAPSHOT_DIR = os.path.join("static", "snapshots")
os.makedirs(SNAPSHOT_DIR, exist_ok=True)


def send_telegram_alert(caption_text, image_bytes=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        if image_bytes:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
            files = {"photo": ("fire_alert.jpg", image_bytes, "image/jpeg")}
            data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption_text}
            requests.post(url, data=data, files=files, timeout=8)
        else:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            data = {"chat_id": TELEGRAM_CHAT_ID, "text": caption_text}
            requests.post(url, data=data, timeout=8)
    except Exception as e:
        print("Telegram error:", e)


def save_snapshot_and_log(trigger_reason, data_snapshot):
    timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    file_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    snap_url = None

    with frame_lock:
        frame_copy = latest_frame

    if frame_copy:
        filename = f"fire_{file_stamp}.jpg"
        filepath = os.path.join(SNAPSHOT_DIR, filename)
        with open(filepath, "wb") as f:
            f.write(frame_copy)
        snap_url = f"/static/snapshots/{filename}"

    entry = {
        "time": timestamp_str,
        "trigger": trigger_reason,
        "gas": data_snapshot["gas"],
        "temperature": data_snapshot["temperature"],
        "distance": data_snapshot["distance"],
        "mode": rover_control["mode"],
        "snapshot": snap_url
    }
    incident_history.insert(0, entry)
    if len(incident_history) > 25:
        incident_history.pop()

    caption = (
        f"🚨 HAZARD ALERT ({trigger_reason})\n"
        f"Time: {timestamp_str}\n"
        f"Mode: {rover_control['mode'].upper()}\n"
        f"Gas: {data_snapshot['gas']} PPM | Temp: {data_snapshot['temperature']}°C | Range: {data_snapshot['distance']} cm"
    )
    threading.Thread(target=send_telegram_alert, args=(caption, frame_copy), daemon=True).start()


@app.route("/")
def index():
    return render_template("index.html", camera_url="/video_feed")


@app.route("/upload_frame", methods=["POST"])
def upload_frame():
    global latest_frame
    if request.data:
        with frame_lock:
            latest_frame = request.data
        return "OK", 200
    return "No frame", 400


def generate_mjpeg():
    while True:
        with frame_lock:
            frame = latest_frame
        if frame:
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n")
        time.sleep(0.1)


@app.route("/video_feed")
def video_feed():
    return Response(generate_mjpeg(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/set_control", methods=["POST"])
def set_control():
    data = request.get_json(silent=True) or {}
    if "mode" in data and data["mode"] in ("auto_fire", "free_roam", "manual"):
        rover_control["mode"] = data["mode"]
        if data["mode"] != "manual":
            rover_control["manual_cmd"] = "stop"
            rover_control["pump_manual"] = False
    if "manual_cmd" in data:
        rover_control["manual_cmd"] = str(data["manual_cmd"])
    if "pump_manual" in data:
        rover_control["pump_manual"] = bool(data["pump_manual"])
    if "servo_angle" in data:
        rover_control["servo_angle"] = max(20, min(160, int(data["servo_angle"])))
    return jsonify({"status": "ok", "control": rover_control})


@app.route("/clear_history", methods=["POST"])
def clear_history():
    incident_history.clear()
    return jsonify({"status": "cleared"})


@app.route("/update_sensors", methods=["POST"])
def update_sensors():
    global alert_sent_for_current_fire
    data = request.get_json(silent=True) or {}

    sensor_data["distance"] = float(data.get("distance", sensor_data["distance"]))
    sensor_data["temperature"] = float(data.get("temperature", sensor_data["temperature"]))
    sensor_data["humidity"] = float(data.get("humidity", sensor_data["humidity"]))
    sensor_data["gas"] = int(data.get("gas", sensor_data["gas"]))
    sensor_data["flame"] = bool(data.get("flame", False))
    sensor_data["last_updated"] = datetime.now().strftime("%H:%M:%S")

    gas_hazard = sensor_data["gas"] >= 500
    hazard_active = sensor_data["flame"] or gas_hazard

    if hazard_active and not alert_sent_for_current_fire:
        alert_sent_for_current_fire = True
        reasons = []
        if sensor_data["flame"]:
            reasons.append("IR FLAME")
        if gas_hazard:
            reasons.append(f"HIGH GAS ({sensor_data['gas']} PPM)")
        save_snapshot_and_log(" + ".join(reasons), dict(sensor_data))
    elif not hazard_active:
        alert_sent_for_current_fire = False

    # Return active mode & manual drive commands directly to the Pico W
    return jsonify({
        "status": "ok",
        "mode": rover_control["mode"],
        "manual_cmd": rover_control["manual_cmd"],
        "pump_manual": rover_control["pump_manual"],
        "servo_angle": rover_control["servo_angle"]
    }), 200


@app.route("/get_data")
def get_data():
    snapshots = []
    if os.path.exists(SNAPSHOT_DIR):
        files = sorted(
            [f for f in os.listdir(SNAPSHOT_DIR) if f.endswith(".jpg")],
            reverse=True
        )
        snapshots = [f"/static/snapshots/{f}" for f in files[:12]]

    return jsonify({
        "sensors": sensor_data,
        "control": rover_control,
        "history": incident_history,
        "snapshots": snapshots
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
