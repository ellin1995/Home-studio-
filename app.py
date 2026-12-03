import email.message
import ipaddress
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator, Optional

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

ALLOWED_DOWNLOAD_HOSTS = {
    host.strip().rstrip(".").encode("idna").decode("ascii").lower()
    for host in os.environ.get("ALLOWED_DOWNLOAD_HOSTS", "").split(",")
    if host.strip()
}
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_BYTES", str(2 * 1024**3)))
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "30"))
MAX_RETRIES = 3
MEDIA_MIME_PREFIXES = ("audio/", "video/")
ALLOWED_MEDIA_EXTENSIONS = {
    ".aac",
    ".flac",
    ".m4a",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}


class UnsafeDownloadUrl(ValueError):
    pass


def validate_download_url(url: str) -> urllib.parse.ParseResult:
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeDownloadUrl("رابط الملف غير صالح.") from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or port not in (None, 443):
        raise UnsafeDownloadUrl("استخدم رابط HTTPS مباشر صالحاً دون بيانات دخول.")

    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise UnsafeDownloadUrl("اسم النطاق غير صالح.") from exc

    if hostname not in ALLOWED_DOWNLOAD_HOSTS:
        raise UnsafeDownloadUrl(
            "نطاق الرابط غير مفعّل. أضفه إلى ALLOWED_DOWNLOAD_HOSTS إذا كنت تملكه أو مخولاً باستخدامه."
        )

    try:
        addresses = {
            result[4][0]
            for result in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        }
    except OSError as exc:
        raise UnsafeDownloadUrl("تعذر العثور على عنوان عام لنطاق الملف.") from exc

    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise UnsafeDownloadUrl("يجب أن يشير النطاق المسموح إلى عناوين إنترنت عامة.")

    return parsed


class AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_upstream(url: str, range_header: Optional[str]):
    validate_download_url(url)
    opener = urllib.request.build_opener(AllowlistedRedirectHandler())
    headers = {
        "User-Agent": "HomeStudioDirectMedia/1.0",
        "Accept": "audio/*, video/*, application/octet-stream;q=0.8",
    }
    if range_header:
        headers["Range"] = range_header

    last_error = None
    for attempt in range(MAX_RETRIES):
        try:
            response = opener.open(
                urllib.request.Request(url, headers=headers, method="GET"),
                timeout=UPSTREAM_TIMEOUT,
            )
            if response.status >= 500 or response.status == 429:
                response.close()
                raise urllib.error.HTTPError(
                    url, response.status, "Temporary upstream failure", response.headers, None
                )
            return response
        except urllib.error.HTTPError as exc:
            last_error = exc
            exc.close()
            if exc.code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == MAX_RETRIES - 1:
                raise
        time.sleep(0.25 * (attempt + 1))

    raise last_error or RuntimeError("تعذر فتح مصدر الملف.")


def safe_filename(upstream, url: str) -> str:
    disposition = email.message.Message()
    disposition["content-disposition"] = upstream.headers.get("Content-Disposition", "")
    filename = disposition.get_filename()
    if not filename:
        filename = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(url).path))
    filename = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", filename or "media")
    filename = re.sub(r"\s+", " ", filename).strip(" .")
    return (filename or "media")[:150]


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "service": "home-studio-direct-media",
            "allowed_hosts": sorted(ALLOWED_DOWNLOAD_HOSTS),
            "max_download_bytes": MAX_DOWNLOAD_BYTES,
        }
    )


@app.route("/download", methods=["POST"])
def download_media():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    range_header = request.headers.get("Range", "").strip()
    if range_header and not re.fullmatch(r"bytes=\d+-\d*", range_header):
        return jsonify({"error": "نطاق الاستئناف غير صالح."}), 416

    try:
        validate_download_url(url)
        upstream = open_upstream(url, range_header or None)
    except UnsafeDownloadUrl as exc:
        return jsonify({"error": str(exc)}), 403
    except urllib.error.HTTPError as exc:
        app.logger.warning("Upstream rejected the direct media request: HTTP %s", exc.code)
        return jsonify({"error": f"رفض مصدر الملف الطلب (HTTP {exc.code}). تحقق من صلاحية الرابط."}), 502
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        app.logger.warning("Direct media source unavailable: %s", exc)
        return jsonify({"error": "تعذر الاتصال بمصدر الملف بعد عدة محاولات. تحقق من الرابط ثم أعد المحاولة."}), 502

    status = upstream.status
    if status not in (200, 206):
        upstream.close()
        return jsonify({"error": f"أعاد مصدر الملف حالة غير متوقعة ({status})."}), 502

    content_range = upstream.headers.get("Content-Range", "")
    range_match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", content_range, re.IGNORECASE)
    if status == 206 and (
        not range_header
        or not range_match
        or int(range_match.group(1)) != int(range_header[6:].split("-", 1)[0])
    ):
        upstream.close()
        return jsonify({"error": "أعاد مصدر الملف نطاق استئناف غير صالح."}), 502

    content_type = upstream.headers.get_content_type().lower()
    extension = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    filename = safe_filename(upstream, url)
    filename_extension = os.path.splitext(filename)[1].lower()
    if not (
        content_type.startswith(MEDIA_MIME_PREFIXES)
        or content_type == "application/octet-stream"
        and (extension in ALLOWED_MEDIA_EXTENSIONS or filename_extension in ALLOWED_MEDIA_EXTENSIONS)
    ):
        upstream.close()
        return jsonify({"error": "الرابط لا يشير إلى ملف صوت أو فيديو مباشر."}), 415

    content_length = upstream.headers.get("Content-Length")
    range_total = int(range_match.group(3)) if range_match and range_match.group(3) != "*" else 0
    if range_total > MAX_DOWNLOAD_BYTES:
        upstream.close()
        return jsonify({"error": "حجم الملف يتجاوز الحد المسموح به للخادم."}), 413
    if content_length:
        try:
            if int(content_length) < 0:
                raise ValueError
            if int(content_length) > MAX_DOWNLOAD_BYTES:
                upstream.close()
                return jsonify({"error": "حجم الملف يتجاوز الحد المسموح به للخادم."}), 413
        except ValueError:
            upstream.close()
            return jsonify({"error": "أرسل مصدر الملف طولاً غير صالح."}), 502

    def stream() -> Iterator[bytes]:
        total = 0
        try:
            while True:
                chunk = upstream.read(128 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    app.logger.warning("Media response exceeded configured size limit")
                    raise RuntimeError("The direct media source exceeded the configured size limit.")
                yield chunk
        finally:
            upstream.close()

    response = Response(
        stream_with_context(stream()),
        status=status,
        content_type=content_type,
        direct_passthrough=True,
    )
    response.headers["Content-Disposition"] = (
        f'attachment; filename="media"; filename*=UTF-8\'\'{urllib.parse.quote(filename)}'
    )
    response.headers["X-Filename"] = urllib.parse.quote(filename)
    response.headers["Accept-Ranges"] = upstream.headers.get("Accept-Ranges", "bytes")
    if content_length:
        response.headers["Content-Length"] = content_length
    content_range = upstream.headers.get("Content-Range")
    if content_range:
        response.headers["Content-Range"] = content_range
    response.headers["Cache-Control"] = "no-store"
    response.call_on_close(upstream.close)
    return response


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
