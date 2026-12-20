"""Real-browser check that a never-ending api body cannot hang a capture."""

import http.server
import threading
import time
import unittest
from unittest import mock

from tinygs_tle import tinygs_station_profile as profile

try:
    import playwright.async_api  # noqa: F401

    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False

PAGE = b"""<html><head><title>station</title></head><body><script>
fetch('/api.tinygs.com/v1/ok').then(r => r.json());
fetch('/api.tinygs.com/v1/stream').then(r => r.text());
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.endswith("/ok"):
            body = b'{"ok": 1}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.endswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"partial": ')
            self.wfile.flush()
            time.sleep(60)  # never finishes within the test
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)


@unittest.skipUnless(HAVE_PLAYWRIGHT, "playwright not installed")
class StreamingBody(unittest.TestCase):
    def test_hung_api_body_is_cut_off(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/station/x@1"
            start = time.monotonic()
            with mock.patch.object(profile, "BODY_TIMEOUT_S", 2):
                capture = profile.fetch_page(url)
            elapsed = time.monotonic() - start
        finally:
            server.shutdown()
        self.assertLess(elapsed, 50, capture)
        by_path = {a["url"].rsplit("/", 1)[-1]: a for a in capture["api"]}
        self.assertEqual(by_path["ok"]["json"], {"ok": 1})
        self.assertIn("not complete", by_path["stream"]["error"])
        self.assertEqual(capture["title"], "station")


if __name__ == "__main__":
    unittest.main()
