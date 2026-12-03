import os
import time
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)

# Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))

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

# Optional ESP32-CAM MJPEG frame buffer
latest_frame = None


def now_ist():
    return datetime.now(IST)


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
    global last_incident_ts
    data = request.get_json(silent=True) or {}

    sensor_data["distance"] = float(data.get("distance", sensor_data["distance"]))
    sensor_data["temperature"] = float(data.get("temperature", sensor_data["temperature"]))
    sensor_data["humidity"] = float(data.get("humidity", sensor_data["humidity"]))
    sensor_data["gas"] = int(data.get("gas", sensor_data["gas"]))
    sensor_data["flame"] = bool(data.get("flame", False))
    sensor_data["last_updated"] = now_ist().strftime("%H:%M:%S")

    # Log hazard incidents at most once every 5 seconds
    flame_hit = sensor_data["flame"]
    gas_hit = sensor_data["gas"] >= 500
    if (flame_hit or gas_hit) and (time.time() - last_incident_ts >= 5.0):
        last_incident_ts = time.time()
        trigger = "IR FLAME + GAS" if (flame_hit and gas_hit) else ("IR FLAME" if flame_hit else "HIGH GAS")
        incident_history.insert(0, {
            "time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "mode": control_state["mode"],
            "gas": sensor_data["gas"],
            "temperature": round(sensor_data["temperature"], 1),
            "distance": round(sensor_data["distance"], 1)
        })
        del incident_history[50:]

    return jsonify(control_state)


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
