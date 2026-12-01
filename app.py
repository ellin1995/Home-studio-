import concurrent.futures
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.parse
import uuid
from typing import Any, Dict, Optional, Tuple

from flask import (
    Flask,
    after_this_request,
    jsonify,
    render_template,
    request,
    send_file,
)
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import DownloadError

# ==============================================================================
# إعداد تطبيق Flask وتفعيل CORS بالكامل لدعم المتصفحات وتطبيقات AppCreator24
# ==============================================================================
app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

CORS(
    app,
    resources={r"/*": {"origins": "*"}},
    expose_headers=["Content-Disposition", "X-Filename"],
)

# المجلد المؤقت للتحميلات (يعمل في /tmp/downloads داخل الحاوية)
DEFAULT_DOWNLOAD_DIR = (
    "/tmp/downloads"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "downloads")
)
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", DEFAULT_DOWNLOAD_DIR)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# مهلة التحميل القصوى بالثواني
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "180"))

# الجودات المدعومة
VALID_MP4_QUALITIES = {"best", "1080", "720", "480", "360"}
VALID_MP3_QUALITIES = {"best", "320k", "192k", "128k"}


class DownloadTimeoutError(Exception):
    """استثناء مخصص عند تجاوز مهلة التحميل المحددة."""


def sanitize_filename(name: str, fallback: str = "media") -> str:
    """تنظيف اسم الملف ليكون آمناً على نظام الملفات وفي ترويسات HTTP."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    return cleaned[:100]


def normalize_quality(fmt: str, raw_quality: Optional[str]) -> str:
    """توحيد صيغة الجودة المطلوبة والتحقق من صحتها."""
    q = str(raw_quality or "best").strip().lower()
    if fmt == "mp4":
        q = q.rstrip("p")
        return q if q in VALID_MP4_QUALITIES else "best"
    if q in {"320", "192", "128"}:
        q = f"{q}k"
    return q if q in VALID_MP3_QUALITIES else "best"


def is_valid_http_url(url: str) -> bool:
    """التحقق من أن الرابط يبدأ ببروتوكول HTTP أو HTTPS ويحوي نطاقاً صحيحاً."""
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    except Exception:
        return False


def build_ydl_options(
    req_dir: str, fmt: str, quality: str, deadline: float
) -> Dict[str, Any]:
    """بناء إعدادات المعالجة المناسبة للصيغة والجودة المطلوبة."""

    def progress_hook(status: Dict[str, Any]) -> None:
        if time.monotonic() > deadline:
            raise DownloadTimeoutError("تجاوزت عملية التنزيل الوقت المسموح به.")

    common_opts: Dict[str, Any] = {
        "outtmpl": os.path.join(req_dir, "%(title).80s [%(id)s].%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "continuedl": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "progress_hooks": [progress_hook],
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

    if fmt == "mp3":
        bitrate_map = {
            "best": "320",
            "320k": "320",
            "192k": "192",
            "128k": "128",
        }
        preferred_bitrate = bitrate_map.get(quality, "192")
        common_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": preferred_bitrate,
                    }
                ],
            }
        )
    else:
        if quality == "best":
            format_selector = (
                "bestvideo[ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/"
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo+bestaudio/"
                "best[ext=mp4]/best"
            )
        else:
            height = int(quality)
            format_selector = (
                f"bestvideo[height<={height}][ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={height}]+bestaudio/"
                f"best[height<={height}][ext=mp4]/"
                f"best[height<={height}]/best"
            )

        common_opts.update(
            {
                "format": format_selector,
                "merge_output_format": "mp4",
                "postprocessor_args": {
                    "merger": ["-movflags", "+faststart"]
                },
            }
        )

    return common_opts


def find_output_file(req_dir: str, expected_ext: str) -> Optional[str]:
    """البحث عن الملف النهائي الناتج داخل مجلد الطلب المؤقت."""
    if not os.path.isdir(req_dir):
        return None

    files = [
        os.path.join(req_dir, f)
        for f in os.listdir(req_dir)
        if os.path.isfile(os.path.join(req_dir, f))
        and not f.endswith((".part", ".ytdl", ".temp"))
    ]
    if not files:
        return None

    matching = [f for f in files if f.lower().endswith(f".{expected_ext}")]
    target_list = matching if matching else files
    return max(target_list, key=os.path.getsize)


def execute_download(
    url: str, fmt: str, quality: str, req_dir: str, deadline: float
) -> Tuple[str, str]:
    """تنفيذ التحميل وإرجاع (مسار_الملف, اسم_الملف_للتحميل)."""
    ydl_opts = build_ydl_options(req_dir, fmt, quality, deadline)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    if time.monotonic() > deadline:
        raise DownloadTimeoutError("تجاوزت عملية المعالجة الوقت المسموح به.")

    output_path = find_output_file(req_dir, fmt)
    if not output_path or not os.path.exists(output_path):
        raise RuntimeError("لم يتم العثور على الملف النهائي بعد المعالجة.")

    title = (info or {}).get("title") or "home_studio_media"
    safe_title = sanitize_filename(title, fallback="home_studio_media")
    actual_ext = os.path.splitext(output_path)[1].lstrip(".").lower() or fmt
    download_filename = f"{safe_title}.{actual_ext}"
    return output_path, download_filename


def map_platform_error(err_text: str) -> str:
    """تحويل رسائل الخطأ القادمة من المنصات إلى رسائل عربية واضحة دون تفاصيل تقنية."""
    lower = (err_text or "").lower()
    if "private" in lower or "login" in lower or "sign in" in lower or "cookies" in lower:
        return "هذا المحتوى خاص أو يتطلب تسجيل الدخول في المنصة، ولا يمكن تنزيله."
    if "unsupported url" in lower:
        return "الرابط المدخل غير مدعوم أو لا يشير إلى مقطع فيديو مباشر."
    if "video unavailable" in lower or "not available" in lower or "removed" in lower:
        return "هذا الفيديو غير متاح حالياً أو تم حذفه من المنصة."
    if "geo" in lower or "country" in lower:
        return "هذا الفيديو مقيد جغرافياً ولا يمكن الوصول إليه عبر الخادم حالياً."
    if "age" in lower:
        return "هذا الفيديو مقيد بالعمر في المنصة المصدر ولا يمكن تنزيله."
    return "تعذر تنزيل الفيديو من المنصة حالياً. يرجى التأكد من الرابط والمحاولة لاحقاً."


@app.route("/", methods=["GET"])
def index():
    """عرض الواجهة الأمامية الرئيسية للتطبيق."""
    return render_template("index.html")


@app.route("/health", methods=["GET"])
def health():
    """مسار فحص جاهزية وإيقاظ الخادم."""
    return jsonify(
        {
            "status": "ok",
            "service": "home-studio-api",
            "timeout_seconds": DOWNLOAD_TIMEOUT,
        }
    ), 200


@app.route("/info", methods=["POST"])
def media_info():
    """جلب معلومات مختصرة عن الفيديو (العنوان والصورة المصغرة) للمعاينة."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()

    if not is_valid_http_url(url):
        return jsonify({"error": "يرجى إدخال رابط فيديو صحيح يبدأ بـ http أو https."}), 400

    def _extract_meta() -> Dict[str, Any]:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 20,
            "nocheckcertificate": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False) or {}

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_extract_meta)
            info = future.result(timeout=30)

        return jsonify(
            {
                "title": info.get("title") or "فيديو جاهز للتنزيل",
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "uploader": info.get("uploader") or info.get("channel"),
            }
        ), 200
    except concurrent.futures.TimeoutError:
        return jsonify({"error": "استغرق جلب بيانات الفيديو وقتاً طويلاً."}), 504
    except DownloadError as exc:
        app.logger.warning("Metadata lookup failed: %s", exc)
        return jsonify({"error": map_platform_error(str(exc))}), 422
    except Exception as exc:
        app.logger.exception("Unexpected error in /info: %s", exc)
        return jsonify({"error": "تعذر قراءة بيانات الفيديو حالياً من الخادم."}), 500


@app.route("/download", methods=["POST", "GET"])
def download_media():
    """
    نقطة النهاية الرئيسية لتحميل الفيديو (MP4) أو الصوت (MP3).
    تستقبل JSON عبر POST:
    {
      "url": "...",
      "format": "mp4" | "mp3",
      "quality": "best" | "1080" | "720" | "480" | "360" | "320k" | "192k" | "128k"
    }
    """
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
    else:
        data = request.args

    url = str(data.get("url") or "").strip()
    fmt = str(data.get("format") or "mp4").strip().lower()
    raw_quality = data.get("quality")

    if not url or not is_valid_http_url(url):
        return (
            jsonify(
                {
                    "error": "الرابط غير صالح. يرجى التأكد من لصق رابط فيديو صحيح من TikTok أو Facebook أو YouTube."
                }
            ),
            400,
        )

    if fmt not in {"mp4", "mp3"}:
        return (
            jsonify({"error": "الصيغة المطلوبة غير مدعومة. اختر mp4 أو mp3 فقط."}),
            400,
        )

    quality = normalize_quality(fmt, raw_quality)

    req_id = uuid.uuid4().hex
    req_dir = os.path.join(DOWNLOAD_DIR, req_id)
    os.makedirs(req_dir, exist_ok=True)

    cleanup_scheduled = False

    def schedule_cleanup() -> None:
        nonlocal cleanup_scheduled
        if cleanup_scheduled:
            return
        cleanup_scheduled = True

        @after_this_request
        def cleanup_after_response(response):
            # حذف المجلد المؤقت تلقائياً بعد إتمام إرسال الملف
            response.call_on_close(
                lambda: shutil.rmtree(req_dir, ignore_errors=True)
            )
            return response

    deadline = time.monotonic() + DOWNLOAD_TIMEOUT

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                execute_download, url, fmt, quality, req_dir, deadline
            )
            output_path, download_filename = future.result(timeout=DOWNLOAD_TIMEOUT)

        schedule_cleanup()

        mimetype = "audio/mpeg" if fmt == "mp3" else "video/mp4"
        response = send_file(
            output_path,
            as_attachment=True,
            download_name=download_filename,
            mimetype=mimetype,
            conditional=False,
        )
        response.headers["X-Filename"] = urllib.parse.quote(download_filename)
        response.headers["Cache-Control"] = "no-store"
        return response

    except (concurrent.futures.TimeoutError, DownloadTimeoutError):
        shutil.rmtree(req_dir, ignore_errors=True)
        return (
            jsonify(
                {
                    "error": "انتهت مهلة التجهيز عبر الخادم. يرجى المحاولة بجودة أقل أو إعادة المحاولة بعد قليل."
                }
            ),
            504,
        )
    except DownloadError as exc:
        shutil.rmtree(req_dir, ignore_errors=True)
        app.logger.warning("Platform download error: %s", exc)
        return jsonify({"error": map_platform_error(str(exc))}), 422
    except Exception as exc:
        shutil.rmtree(req_dir, ignore_errors=True)
        app.logger.exception("Server processing error: %s", exc)
        return (
            jsonify(
                {
                    "error": "حدث خطأ غير متوقع أثناء تجهيز الملف عبر الخادم. يرجى المحاولة مرة أخرى."
                }
            ),
            500,
        )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
