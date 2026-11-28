import os
import time
from datetime import datetime
from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)

# Folder where fire detection snapshots are saved
SNAPSHOT_DIR = os.path.join("static", "snapshots")
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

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

def save_fire_snapshot():
    """Saves the latest received camera JPEG frame when fire is detected."""
    global last_snapshot_time, latest_frame
    current_time = time.time()

    # 5-second cooldown between automatic snapshots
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
    global latest_data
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