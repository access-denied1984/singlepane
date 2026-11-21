"""The cutover rehearsal's mandatory negative scenes: without the two 403 tokens the rehearsal is incomplete (not 0),
and with them it confirms the tick's own request met the status 403 on the read path and on the write path."""
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "live"))
import rehearse_cutover as rc  # noqa: E402


def serve(status_of):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            if self.command == "POST":
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
            code = status_of(self.command)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"[]")
        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


class Mandatory(unittest.TestCase):
    def run_main(self, *tokens):
        with tempfile.NamedTemporaryFile("w", suffix=".tok") as token:
            token.write("t")
            token.flush()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                try:
                    code = rc.main("http://127.0.0.1:9/api/v1/repos/o/r", token.name, *tokens)
                except SystemExit as stop:
                    code = stop.code
            return code, out.getvalue()

    def test_no_403_tokens_is_an_incomplete_result_not_zero(self):
        code, out = self.run_main()
        self.assertNotIn(code, (0, None))
        self.assertIn("403", str(code) + out)

    def test_one_missing_token_is_incomplete_too(self):
        for tokens in (("/x", None), (None, "/x")):
            code, out = self.run_main(*tokens)
            self.assertNotIn(code, (0, None), tokens)


class Observed(unittest.TestCase):
    """The 403 scenes watch the tick's own requests through a loopback recorder, not a probe with the same token."""
    server = proxy = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if self.proxy:
            self.proxy.close()

    def test_recorder_keeps_method_path_status_and_token_of_what_passes(self):
        self.server, seen = serve(lambda method: 403)
        self.proxy = rc.Recorder(f"http://127.0.0.1:{self.server.server_port}/api/v1/repos/o/r")
        request = urllib.request.Request(self.proxy.api + "/issues/7/comments", method="POST", data=b"{}",
                                         headers={"Authorization": "token abc"})
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(refused.exception.code, 403)
        self.assertEqual(self.proxy.entries, [("POST", "/api/v1/repos/o/r/issues/7/comments", 403, "token abc")])
        self.assertEqual([(m, p) for m, p, _ in seen], [("POST", "/api/v1/repos/o/r/issues/7/comments")])

    def test_a_tick_that_never_reached_the_write_is_not_a_confirmed_403(self):
        """The substitution: the tick stops early (config, network, no budget); no write was sent, so no 403 on it."""
        reads = [("GET", "/api/v1/repos/o/r/issues?state=all&limit=50", 200, "token r")]
        ok, detail = rc.tick_met_403(reads, "write", 7)
        self.assertFalse(ok, detail)
        ok, detail = rc.tick_met_403([], "read", 7)
        self.assertFalse(ok, detail)

    def test_the_claim_post_answered_403_confirms_the_write(self):
        entries = [("GET", "/api/v1/repos/o/r/issues?state=all", 200, "token r"),
                   ("POST", "/api/v1/repos/o/r/issues/7/comments", 403, "token r")]
        self.assertTrue(rc.tick_met_403(entries, "write", 7)[0])

    def test_a_write_to_another_card_or_another_status_does_not_confirm(self):
        other = [("POST", "/api/v1/repos/o/r/issues/8/comments", 403, "t")]
        self.assertFalse(rc.tick_met_403(other, "write", 7)[0])
        self.assertFalse(rc.tick_met_403([("POST", "/api/v1/repos/o/r/issues/7/comments", 201, "t")], "write", 7)[0])
        self.assertFalse(rc.tick_met_403([("POST", "/api/v1/repos/o/r/issues/7/comments", 403, "t"),
                                          ("POST", "/api/v1/repos/o/r/issues/7/comments", 201, "t")], "write", 7)[0])

    def test_a_read_needs_a_get_of_the_issues_answered_403(self):
        self.assertTrue(rc.tick_met_403([("GET", "/api/v1/repos/o/r/issues?state=all", 403, "t")], "read", 7)[0])
        self.assertFalse(rc.tick_met_403([("GET", "/api/v1/repos/o/r/labels", 403, "t")], "read", 7)[0])
        self.assertFalse(rc.tick_met_403([("GET", "/api/v1/repos/o/r/issues?state=all", 200, "t")], "read", 7)[0])


if __name__ == "__main__":
    unittest.main()
