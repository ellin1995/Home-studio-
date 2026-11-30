import os
import uuid
import glob
import shutil
import subprocess
from flask import Flask, render_template, request, jsonify, send_file, after_this_request

app = Flask(__name__)

BASE_TMP = "/tmp/downloads"
os.makedirs(BASE_TMP, exist_ok=True)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/download", methods=["POST", "OPTIONS"])
def download():
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not url:
        return jsonify({"ok": False, "message": "يرجى إدخال رابط صحيح."}), 400

    job_id = str(uuid.uuid4())
    job_dir = os.path.join(BASE_TMP, job_id)
    os.makedirs(job_dir, exist_ok=True)

    out_tmpl = os.path.join(job_dir, "%(title).80s.%(ext)s")
    cmd = [
        "yt-dlp",
        "-f", "best[ext=mp4]/best",
        "-o", out_tmpl,
        "--no-playlist",
        url
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if result.returncode != 0:
            shutil.rmtree(job_dir, ignore_errors=True)
            return jsonify({
                "ok": False,
                "message": f"تعذر التحميل من المنصة:\n{result.stderr[-350:]}"
            }), 400

        files = [f for f in glob.glob(os.path.join(job_dir, "*")) if os.path.isfile(f)]
        if not files:
            shutil.rmtree(job_dir, ignore_errors=True)
            return jsonify({"ok": False, "message": "لم يتم العثور على ملف الفيديو بعد التحميل."}), 500

        target_file = files[0]

        @after_this_request
        def cleanup(response):
            shutil.rmtree(job_dir, ignore_errors=True)
            return response

        return send_file(target_file, as_attachment=True)

    except subprocess.TimeoutExpired:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"ok": False, "message": "انتهت مهلة التحميل، جرّب مقطعاً أقصر."}), 504
    except Exception as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"ok": False, "message": f"خطأ في الخادم: {str(e)}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
