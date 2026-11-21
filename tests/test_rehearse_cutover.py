"""The cutover rehearsal's mandatory negative scenes: without the two 403 tokens the rehearsal is incomplete (not 0),
and with them it confirms the status 403 on the read path and on the write path, not only that nothing changed."""
import io
import json
import sys
import tempfile
import threading
import unittest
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


class Confirm(unittest.TestCase):
    def tearDown(self):
        self.server.shutdown()

    def api(self):
        return f"http://127.0.0.1:{self.server.server_port}/api/v1/repos/o/r"

    def token(self):
        path = Path(tempfile.mkdtemp()) / "tok"
        path.write_text("secret\n")
        return str(path)

    def test_read_probe_is_a_get_of_issues_and_needs_403(self):
        self.server, seen = serve(lambda method: 403)
        self.assertEqual(rc.denied_status(self.api(), self.token(), "read", 7), 403)
        self.assertEqual([(m, p) for m, p, _ in seen], [("GET", "/api/v1/repos/o/r/issues?state=all&limit=1")])
        self.assertEqual(seen[0][2], "token secret")

    def test_write_probe_is_a_post_of_a_comment_and_needs_403(self):
        self.server, seen = serve(lambda method: 403)
        self.assertEqual(rc.denied_status(self.api(), self.token(), "write", 7), 403)
        self.assertEqual([(m, p) for m, p, _ in seen], [("POST", "/api/v1/repos/o/r/issues/7/comments")])

    def test_another_status_is_reported_as_it_is(self):
        self.server, _ = serve(lambda method: 200)
        self.assertEqual(rc.denied_status(self.api(), self.token(), "read", 7), 200)
        self.assertEqual(rc.denied_status(self.api(), self.token(), "write", 7), 200)

    def test_an_unreachable_server_is_not_a_403(self):
        self.server, _ = serve(lambda method: 403)
        api = self.api().replace(str(self.server.server_port), "9")
        self.assertNotEqual(rc.denied_status(api, self.token(), "read", 7), 403)


if __name__ == "__main__":
    unittest.main()
