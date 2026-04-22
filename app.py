import os
import sys
import uuid
import queue
import threading
import subprocess
from pathlib import Path
from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
CORS(app)  # Allow requests from Lovable frontend

sessions: dict = {}


@app.route("/")
def index():
    return jsonify(status="JobGuys.ai Bot Server is running")


@app.route("/api/start", methods=["POST"])
def api_start():
    job_url = (request.form.get("job_url") or "").strip()
    resume_file = request.files.get("resume")

    if not job_url:
        return jsonify(error="Job URL is required"), 400
    if not resume_file:
        return jsonify(error="Resume PDF is required"), 400

    sid = uuid.uuid4().hex[:10]
    filename = secure_filename(f"resume_{sid}.pdf")
    resume_path = UPLOAD_DIR / filename
    resume_file.save(str(resume_path))

    log_q: queue.Queue = queue.Queue()
    sessions[sid] = {"queue": log_q, "done": False, "process": None}

    def _run():
        env = os.environ.copy()
        env["BOT_JOB_URL"] = job_url
        env["BOT_RESUME_PATH"] = str(resume_path)
        env["PYTHONUNBUFFERED"] = "1"

        is_workday = any(x in job_url.lower() for x in ["myworkdayjobs.com", "workday.com/wday"])
        bot_script = "workday_bot.py" if is_workday else "bot.py"

        proc = subprocess.Popen(
            [sys.executable, str(BASE_DIR / bot_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        sessions[sid]["process"] = proc
        for line in proc.stdout:
            log_q.put(line.rstrip("\n"))
        proc.wait()
        sessions[sid]["done"] = True
        log_q.put(None)

    threading.Thread(target=_run, daemon=True).start()
    return jsonify(session_id=sid)


@app.route("/api/stream/<sid>")
def api_stream(sid):
    sess = sessions.get(sid)
    if not sess:
        return jsonify(error="Not found"), 404

    def _gen():
        q = sess["queue"]
        while True:
            try:
                msg = q.get(timeout=30)
                if msg is None:
                    yield "data: __DONE__\n\n"
                    return
                safe = msg.replace("\n", " ").replace("\r", "")
                yield f"data: {safe}\n\n"
            except queue.Empty:
                yield "data: __PING__\n\n"

    return Response(
        stream_with_context(_gen()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/stop/<sid>", methods=["POST"])
def api_stop(sid):
    sess = sessions.get(sid)
    if sess and sess.get("process"):
        sess["process"].terminate()
        sessions[sid]["done"] = True
        return jsonify(ok=True)
    return jsonify(error="Not found"), 404


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"JobGuys.ai Bot Server → http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
