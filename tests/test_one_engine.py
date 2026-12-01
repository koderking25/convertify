"""Only one engine, and only ours.

Treating "something is listening on the port" as "we must already be open" means starting no
engine and then showing whatever that something serves, in a window with Convertify's name on
it. Midify had exactly this and would have opened onto a page titled "WiFi Lab", so the same
question gets asked here: is the thing answering actually ours?
"""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "convertify"))
sys.path.insert(0, str(ROOT / "convertify"))


def serve(reply):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):                                   # noqa: N802
            body = json.dumps(reply).encode() if reply is not None else b"<html>no</html>"
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def window():
    """window.py imports AppKit at the top, which a test run has no business doing."""
    import importlib.util
    src = (ROOT / "convertify" / "window.py").read_text()
    wanted = []
    for block in ("def port_in_use", "def ours_is_running", "def pick_a_port"):
        start = src.index(block)
        end = src.index("\n\n\n", start)
        wanted.append(src[start:end])
    ns = {"socket": __import__("socket"), "os": __import__("os"),
          "PORTS": (8766, 8776, 8786, 8796)}
    exec("\n\n".join(wanted), ns)                           # noqa: S102
    return ns


CONVERTIFY_SAYS = {"save_to": "/x", "downloader": "2026.1.1",
                   "qualities": ["320"], "drives": [],
                   "formats": {"mp3": "MP3"}, "fast": ["m4a"], "version": "1.4.3"}


class ItIsOnlyOursThatCounts(unittest.TestCase):
    def setUp(self):
        self.w = window()

    def test_our_own_engine_is_recognised(self):
        httpd, port = serve(CONVERTIFY_SAYS)
        try:
            self.assertTrue(self.w["ours_is_running"](port))
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_another_programs_web_app_is_not_mistaken_for_ours(self):
        httpd, port = serve({"error": "not found"})
        try:
            self.assertFalse(self.w["ours_is_running"](port))
            self.assertTrue(self.w["port_in_use"](port), "the port is busy, which is the case")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_a_plain_page_is_not_mistaken_for_ours(self):
        httpd, port = serve(None)
        try:
            self.assertFalse(self.w["ours_is_running"](port))
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_midifys_engine_is_not_mistaken_for_ours_either(self):
        # They are cousins on neighbouring ports; one answering is not the other.
        httpd, port = serve({"models_state": "ready", "modes": {}, "version": "1.12.0"})
        try:
            self.assertFalse(self.w["ours_is_running"](port))
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_nothing_there_at_all(self):
        httpd, port = serve(CONVERTIFY_SAYS)
        httpd.shutdown(); httpd.server_close()
        self.assertFalse(self.w["ours_is_running"](port))
        self.assertFalse(self.w["port_in_use"](port))

    def test_a_port_held_by_something_else_is_explained(self):
        src = (ROOT / "convertify" / "window.py").read_text()
        self.assertIn("taken_by_someone_else", src)
        self.assertIn("is using port", src, "it should say which port and why")


class TheExplanationActuallyAppears(unittest.TestCase):
    def test_it_loads_a_page_rather_than_editing_one(self):
        src = (ROOT / "convertify" / "window.py").read_text()
        spot = src[src.index("taken_by_someone_else:"):]
        spot = spot[:spot.index("return")]
        self.assertIn("loadHTMLString", spot)
        self.assertNotIn("evaluateJavaScript", spot,
                         "editing a page that may not be there yet can silently do nothing")


class ItFindsADoor(unittest.TestCase):
    def setUp(self):
        self.w = window()
        __import__("os").environ.pop("CONVERTIFY_PORT", None)

    def test_the_usual_port_is_the_first_choice(self):
        self.w["ours_is_running"] = lambda p: False
        self.w["port_in_use"] = lambda p: False
        self.assertEqual(self.w["pick_a_port"](), 8766)

    def test_a_squatter_moves_it_along_rather_than_stopping_it(self):
        self.w["ours_is_running"] = lambda p: False
        self.w["port_in_use"] = lambda p: p == 8766
        self.assertEqual(self.w["pick_a_port"](), 8776)

    def test_our_own_engine_is_joined_wherever_it_is(self):
        self.w["ours_is_running"] = lambda p: p == 8786
        self.w["port_in_use"] = lambda p: True
        self.assertEqual(self.w["pick_a_port"](), 8786)

    def test_the_other_apps_ports_are_left_alone(self):
        # The list it will actually try, not every number that appears in the file: an earlier
        # version of this read the comment explaining the rule and failed on it.
        import ast
        import re
        src = (ROOT / "convertify" / "window.py").read_text()
        listed = ast.literal_eval(re.search(r"^PORTS = (\([^)]*\))", src, re.M).group(1))
        for theirs in (8765, 8775, 8785, 8795):
            self.assertNotIn(theirs, listed, "that one belongs to the other app")
        self.assertEqual(listed[0], 8766, "its own usual door comes first")


if __name__ == "__main__":
    unittest.main(verbosity=2)
