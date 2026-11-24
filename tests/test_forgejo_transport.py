"""Forgejo HTTP contract against a recording loopback server."""
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from agent_harness.adapters.forgejo import client as forgejo_client
from agent_harness.ports import tracker
from agent_harness.settings.config import Project

TOKEN = "test-scope-token"
HOST = "tracker.example.invalid"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def dispatch(self):
        server = cast(RecordingServer, self.server)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        server.requests.append((self.command, self.path, self.headers, body))
        status, headers, payload = server.replies.pop(0)
        if status is None:
            self.close_connection = True
            return
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if headers.get("Connection") == "close":
            data = data[:len(data) // 2]
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = dispatch


class RecordingServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = []
        self.replies = []


def ok(payload, **headers):
    return 200, headers, payload


class ForgejoTransport(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name)
        env = patch.dict(os.environ, {"HOME": work.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.server = RecordingServer()
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.api = f"http://127.0.0.1:{self.server.server_port}/api/v1/repos/o/r"

    def client(self, api=None):
        client = forgejo_client.Forgejo(api or self.api, TOKEN)
        if hasattr(client, "disconnect"):
            self.addCleanup(client.disconnect)
        return client

    def test_lost_write_response_is_an_unknown_outcome_and_is_never_replayed(self):
        client = self.client()
        for method in ("POST", "PATCH", "PUT", "DELETE"):
            with self.subTest(method=method):
                self.server.replies[:] = [(None, {}, None), ok({"unexpected": "replay"})]
                self.server.requests.clear()
                try:
                    with self.assertRaises(tracker.TrackerError) as caught:
                        client.call(method, "/issues/1", {"title": "test"})
                finally:
                    self.assertEqual([r[0] for r in self.server.requests], [method])
                self.assertIsNone(caught.exception.status)
                self.assertIn("исход записи неизвестен", str(caught.exception))

    def test_get_retries_a_dropped_response_and_a_truncated_body(self):
        self.server.replies[:] = [(None, {}, None), ok({"partial": True}, Connection="close"), ok({"number": 1})]
        self.assertEqual(self.client().issue(1)["number"], 1)
        self.assertEqual([r[0] for r in self.server.requests], ["GET"] * 3)

    def test_get_retries_a_truncated_http_error_before_reporting_status(self):
        self.server.replies[:] = [(502, {"Connection": "close"}, {"message": "cut"}), ok({"number": 1})]
        self.assertEqual(self.client().issue(1)["number"], 1)
        self.assertEqual(len(self.server.requests), 2)

    def test_ipv6_loopback_without_a_port_keeps_the_host_and_scheme_default(self):
        for scheme, port in (("http", 80), ("https", 443)):
            with self.subTest(scheme=scheme):
                link = self.client(f"{scheme}://[::1]/api/v1/repos/o/r").connection()
                self.assertEqual((link.host, link.port), ("::1", port))

    def test_short_page_does_not_stop_until_total(self):
        self.server.replies[:] = [ok([{"id": 1}], **{"X-Total-Count": "2"}),
                                 ok([{"id": 2}], **{"X-Total-Count": "2"})]
        self.assertEqual(self.client().pages("/issues", {"state": "all"}), [{"id": 1}, {"id": 2}])
        queries = [parse_qs(urlsplit(r[1]).query) for r in self.server.requests]
        self.assertEqual(queries, [{"state": ["all"], "limit": ["50"], "page": [str(i)]} for i in (1, 2)])

    def test_repeated_page_is_an_error(self):
        self.server.replies[:] = [ok([{"id": 1}]), ok([{"id": 1, "title": "changed"}])]
        with self.assertRaisesRegex(tracker.TrackerError, "страница 2 повторяет"):
            self.client().pages("/issues")
        self.assertEqual(len(self.server.requests), 2)

    def test_redirect_is_an_http_error_and_is_not_followed(self):
        self.server.replies[:] = [(302, {"Location": f"{self.api}/moved"}, {}), ok({"wrong": "target"})]
        with self.assertRaises(tracker.TrackerError) as caught:
            self.client().call("GET", "/issues/1")
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual([r[1] for r in self.server.requests], ["/api/v1/repos/o/r/issues/1"])

    def test_scope_refusal_preserves_http_status_and_masks_the_token(self):
        self.server.replies[:] = [(403, {}, {"message": f"missing scope for {TOKEN}"})]
        with self.assertRaises(tracker.TrackerError) as caught:
            self.client().issue(1)
        self.assertEqual(caught.exception.status, 403)
        self.assertIn("HTTP 403: missing scope", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(len(self.server.requests), 1)

    def test_external_host_without_proxy_or_allowlist_never_connects(self):
        with patch.object(socket, "create_connection") as connect:
            with self.assertRaisesRegex(tracker.TrackerError, "SOCKS5"):
                self.client(f"https://{HOST}/api/v1/repos/o/r").issue(1)
        connect.assert_not_called()

    def test_explicit_tracker_api_does_not_read_origin(self):
        token_file = self.home / "token"
        token_file.write_text(TOKEN + "\n")
        self.server.replies[:] = [ok({"number": 1})]
        project = Project("p", "/no-such-git-dir", "P", api=self.api, token_file=str(token_file))
        with patch.object(subprocess, "run", side_effect=AssertionError("origin must not be read")):
            client = tracker.build(project)
            self.assertEqual(client.issue(1)["number"], 1)
        if hasattr(client, "disconnect"):
            self.addCleanup(client.disconnect)
        self.assertEqual(self.server.requests[0][2]["Authorization"], f"token {TOKEN}")

    def test_default_tracker_api_uses_origin(self):
        token_file = self.home / "token"
        token_file.write_text(TOKEN + "\n")
        remote = self.api.split("/api/v1/")[0] + "/o/r.git"
        project = Project("p", "/git-dir", "P", token_file=str(token_file))
        with patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=remote + "\n")) as git:
            client = tracker.build(project)
        self.assertEqual(client.api, self.api)
        self.assertEqual(git.call_args.args[0], ["git", "-C", "/git-dir", "remote", "get-url", "origin"])

    def test_multipart_body_and_type_are_sent_verbatim(self):
        from agent_harness.adapters.forgejo.forgejo_transport import multipart

        self.server.replies[:] = [ok({"id": 1})]
        data, content_type = multipart("attachment", "report.txt", b"payload\x00\xff")
        client = self.client()
        self.assertEqual(client.request("POST", "/issues/1/assets", form=(data, content_type)), {"id": 1})
        method, path, headers, body = self.server.requests[0]
        self.assertEqual((method, path), ("POST", "/api/v1/repos/o/r/issues/1/assets"))
        self.assertEqual(headers["Content-Type"], content_type)
        self.assertEqual(body, data)
        self.assertIn(b'name="attachment"; filename="report.txt"\r\nContent-Type: text/plain', body)
        self.assertIn(b"\r\n\r\npayload\x00\xff\r\n", body)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is needed for a local test certificate")
    def test_socks_resolves_the_target_by_name_and_tls_uses_the_local_ca(self):
        cert, key = self.home / "cert.pem", self.home / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={HOST}",
                        "-addext", f"subjectAltName=DNS:{HOST}"], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        accepted = []
        accept = self.server.get_request

        def get_request():
            connection, address = accept()
            connection.settimeout(2)
            try:
                with connection.makefile("rb", buffering=0) as incoming:
                    greeting = incoming.read(3)
                    connection.sendall(b"\x05\x00")
                    head = incoming.read(5)
                    name = incoming.read(head[4])
                    port = int.from_bytes(incoming.read(2), "big")
                    accepted.append((greeting, head[:4], name, port))
                    connection.sendall(b"\x05\x00\x00\x01" + bytes(6))
                return tls.wrap_socket(connection, server_side=True), address
            except (OSError, IndexError):
                connection.close()
                raise OSError("SOCKS5 or TLS handshake failed") from None

        self.server.get_request = get_request
        self.server.replies[:] = [ok({"number": 1})]
        local = self.home / ".config" / "forgejo"
        local.mkdir(parents=True)
        (local / "socks").write_text(f"127.0.0.1:{self.server.server_port}\n")
        api = f"https://{HOST}:8443/api/v1/repos/o/r"
        with self.assertRaisesRegex(tracker.TrackerError, "CERTIFICATE_VERIFY_FAILED"):
            self.client(api).issue(1)
        self.assertEqual(self.server.requests, [])
        (local / "ca-file").write_text(f"{cert}\n")
        self.assertEqual(self.client(api).issue(1)["number"], 1)
        self.assertEqual(accepted, [(b"\x05\x01\x00", b"\x05\x01\x00\x03", HOST.encode(), 8443)] * 4)
