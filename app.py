import os
import time
import threading
import requests
from datetime import datetime
from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)

# Folder where fire detection snapshots are saved
SNAPSHOT_DIR = os.path.join("static", "snapshots")
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

# Read Telegram credentials securely from Render Environment Variables
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

# Latest sensor telemetry in memory
latest_data = {
    "distance": 0.0,
    "temperature": 0.0,
    "humidity": 0.0,
    "gas": 0,
    "flame": False,
    "last_updated": "Waiting for rover..."
}

# Stores the latest JPEG frame pushed by ESP32-CAM
latest_frame = None
last_snapshot_time = 0
alert_sent_for_current_fire = False  # Ensures only ONE Telegram alert per fire event

def send_telegram_alert(frame_bytes, sensor_snapshot):
    """Sends a single private Telegram fire alert (with camera photo if available)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TELEGRAM] Skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set.")
        return

    caption = (
        f"🚨 CRITICAL FIRE ALERT!\n"
        f"• Temp: {sensor_snapshot.get('temperature')}°C | Humidity: {sensor_snapshot.get('humidity')}%\n"
        f"• Gas/Smoke: {sensor_snapshot.get('gas')} PPM\n"
        f"• Obstacle Distance: {sensor_snapshot.get('distance')} cm\n"
        f"• Time: {sensor_snapshot.get('last_updated')}\n"
        f"🔗 Live Dashboard: https://smart-fire-fighting-robot.onrender.com/"
    )

    try:
        if frame_bytes:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
            files = {"photo": ("fire_alert.jpg", frame_bytes, "image/jpeg")}
            data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption}
            res = requests.post(url, data=data, files=files, timeout=15)
        else:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            data = {"chat_id": TELEGRAM_CHAT_ID, "text": caption}
            res = requests.post(url, data=data, timeout=15)

        print(f"[TELEGRAM] Alert response: {res.status_code}")
    except Exception as e:
        print(f"[TELEGRAM] Failed to send alert: {e}")

def save_fire_snapshot():
    """Saves the latest camera JPEG frame when fire is detected."""
    global last_snapshot_time, latest_frame
    current_time = time.time()

    # 5-second cooldown between automatic dashboard snapshots
    if latest_frame is None or (current_time - last_snapshot_time < 5):
        return

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"fire_{timestamp}.jpg"
    filepath = os.path.join(SNAPSHOT_DIR, filename)

    with open(filepath, "wb") as f:
        f.write(latest_frame)

    last_snapshot_time = current_time
    print(f"[ALERT] Fire snapshot saved: {filename}")

@app.route("/")
def index():
    return render_template("index.html", camera_url="/video_feed")

@app.route("/upload_frame", methods=["POST"])
def upload_frame():
    """Endpoint where ESP32-CAM posts raw JPEG frames."""
    global latest_frame
    if request.data:
        latest_frame = request.data
        return "OK", 200
    return "No frame data", 400

def generate_mjpeg():
    """Streams the latest received frames to the browser as MJPEG."""
    while True:
        if latest_frame is not None:
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" + latest_frame + b"\r\n")
        time.sleep(0.15)

@app.route("/video_feed")
def video_feed():
    return Response(generate_mjpeg(), mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/update_sensors", methods=["POST"])
def update_sensors():
    """Endpoint where Raspberry Pi Pico W sends sensor JSON data."""
    global latest_data, alert_sent_for_current_fire
    data = request.get_json(silent=True)

    if data:
        latest_data["distance"] = data.get("distance", 0.0)
        latest_data["temperature"] = data.get("temperature", 0.0)
        latest_data["humidity"] = data.get("humidity", 0.0)
        latest_data["gas"] = data.get("gas", 0)
        latest_data["flame"] = bool(data.get("flame", False))
        latest_data["last_updated"] = datetime.now().strftime("%H:%M:%S")

        if latest_data["flame"]:
            save_fire_snapshot()

            # Send Telegram notification ONLY ONCE until the fire is cleared
            if not alert_sent_for_current_fire:
                alert_sent_for_current_fire = True
                threading.Thread(
                    target=send_telegram_alert,
                    args=(latest_frame, dict(latest_data)),
                    daemon=True
                ).start()
        else:
            # Reset flag once flame is extinguished so future fires alert again
            alert_sent_for_current_fire = False

        return jsonify({"status": "success"}), 200
    return jsonify({"status": "invalid data"}), 400

@app.route("/get_data", methods=["GET"])
def get_data():
    """Endpoint the webpage polls every second for live telemetry & snapshots."""
    files = sorted(os.listdir(SNAPSHOT_DIR), reverse=True)
    snapshots = [f"/static/snapshots/{f}" for f in files if f.endswith(".jpg")][:6]

    return jsonify({
        "sensors": latest_data,
        "snapshots": snapshots
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)