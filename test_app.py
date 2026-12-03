import email.message
import unittest
from unittest import mock

import app


class FakeUpstream:
    def __init__(self, body=b"video", status=200):
        self.status = status
        self.headers = email.message.Message()
        self.headers["Content-Type"] = "video/mp4"
        self.headers["Content-Length"] = str(len(body))
        self.headers["Accept-Ranges"] = "bytes"
        self.body = body
        self.closed = False

    def read(self, size=-1):
        body, self.body = self.body, b""
        return body

    def close(self):
        self.closed = True


class DownloadPolicyTests(unittest.TestCase):
    def setUp(self):
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()

    def test_health_reports_empty_allowlist(self):
        with mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", set()):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["allowed_hosts"], [])

    def test_non_allowlisted_platform_url_is_rejected(self):
        with mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", set()):
            response = self.client.post("/download", json={"url": "https://www.youtube.com/watch?v=example"})
        self.assertEqual(response.status_code, 403)

    def test_private_address_is_rejected(self):
        with (
            mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", {"media.example"}),
            mock.patch.object(
                app.socket,
                "getaddrinfo",
                return_value=[(None, None, None, None, ("127.0.0.1", 443))],
            ),
        ):
            with self.assertRaises(app.UnsafeDownloadUrl):
                app.validate_download_url("https://media.example/video.mp4")

    def test_allowlisted_media_streams_with_download_headers(self):
        upstream = FakeUpstream()
        with (
            mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", {"media.example"}),
            mock.patch.object(app.socket, "getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))
            ]),
            mock.patch.object(app, "open_upstream", return_value=upstream),
        ):
            response = self.client.post(
                "/download",
                json={"url": "https://media.example/clip.mp4"},
                buffered=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"video")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(response.headers["Accept-Ranges"], "bytes")
        self.assertTrue(upstream.closed)

    def test_non_media_content_is_rejected(self):
        upstream = FakeUpstream()
        upstream.headers.replace_header("Content-Type", "text/html")
        with (
            mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", {"media.example"}),
            mock.patch.object(app.socket, "getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))
            ]),
            mock.patch.object(app, "open_upstream", return_value=upstream),
        ):
            response = self.client.post("/download", json={"url": "https://media.example/page"})
        self.assertEqual(response.status_code, 415)
        self.assertTrue(upstream.closed)

    def test_resume_range_is_forwarded_to_source(self):
        upstream = FakeUpstream(body=b"deo", status=206)
        upstream.headers["Content-Range"] = "bytes 2-4/5"
        with (
            mock.patch.object(app, "ALLOWED_DOWNLOAD_HOSTS", {"media.example"}),
            mock.patch.object(app.socket, "getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))
            ]),
            mock.patch.object(app, "open_upstream", return_value=upstream) as open_source,
        ):
            response = self.client.post(
                "/download",
                json={"url": "https://media.example/clip.mp4"},
                headers={"Range": "bytes=2-"},
                buffered=True,
            )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b"deo")
        open_source.assert_called_once_with("https://media.example/clip.mp4", "bytes=2-")


if __name__ == "__main__":
    unittest.main()
