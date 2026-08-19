import contextlib
import http.server
import shutil
import socket
import ssl
import subprocess
import threading
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.transport_security import ProbeConfig, certificate_expiry_state, probe_http, probe_legacy_tls_rejection, probe_tls


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    status = 200
    location = None

    def do_GET(self):
        self.send_response(self.status)
        if self.location:
            self.send_header("Location", self.location)
        self.end_headers()
        self.wfile.write(b"fixture")

    def log_message(self, *_args):
        pass


class _QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, _request, _client_address):
        pass


@contextlib.contextmanager
def _server(handler, tls_context=None):
    server = _QuietServer(("127.0.0.1", 0), handler)
    if tls_context:
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _certificate(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required to mint the test certificate")
    key = tmp_path / "key.pem"
    cert = tmp_path / "cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    return key, cert


def test_trusted_local_tls_records_protocol_cipher_and_expiry(tmp_path: Path) -> None:
    key, cert = _certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    with _server(_QuietHandler, context) as server:
        entries = probe_tls(ProbeConfig(f"https://localhost:{server.server_port}", ca_file=cert))
    assert {entry["op"] for entry in entries} == {
        "tls_trust", "tls_chain", "tls_hostname", "tls_expiry", "tls_version", "tls_cipher_metadata",
        "tls_minimum",
    }
    assert all(entry["state"] == "passed" for entry in entries)


def test_untrusted_and_hostname_mismatch_fail_closed(tmp_path: Path) -> None:
    key, cert = _certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with _server(_QuietHandler, context) as server:
        untrusted = probe_tls(ProbeConfig(f"https://localhost:{server.server_port}"))
        mismatch = probe_tls(ProbeConfig(f"https://127.0.0.1:{server.server_port}", ca_file=cert))
    assert untrusted[0]["state"] == "failed"
    assert mismatch[0]["state"] == "failed"


def test_plaintext_success_is_rejected() -> None:
    with _server(_QuietHandler) as server:
        result = probe_http(ProbeConfig(f"https://127.0.0.1:{server.server_port}"))
    assert result["state"] == "failed"
    assert result["error_code"] == "PlaintextAccepted"


def test_same_origin_https_redirect_is_accepted() -> None:
    class Redirect(_QuietHandler):
        status = 308
        location = "https://127.0.0.1/"

    with _server(Redirect) as server:
        result = probe_http(ProbeConfig(f"https://127.0.0.1:{server.server_port}"))
    assert result["state"] == "passed"


def test_downgrade_or_cross_origin_redirect_is_rejected() -> None:
    class Redirect(_QuietHandler):
        status = 302
        location = "http://other.example/"

    with _server(Redirect) as server:
        result = probe_http(ProbeConfig(f"https://127.0.0.1:{server.server_port}"))
    assert result["state"] == "failed"


@contextlib.contextmanager
def _plaintext_listener(on_accept):
    """Accept one plaintext connection on an open listener and hand it to on_accept."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(10)
    def serve():
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        try:
            on_accept(connection)
        finally:
            connection.close()
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        thread.join(timeout=10)


def test_plaintext_refusal_is_accepted() -> None:
    with _plaintext_listener(lambda connection: None) as port:
        result = probe_http(ProbeConfig(f"https://127.0.0.1:{port}", timeout_seconds=5))
    assert result["state"] == "passed"
    assert result["error_code"] == "PlaintextRefused"


def test_plaintext_timeout_is_harness_error() -> None:
    with _plaintext_listener(lambda connection: time.sleep(3)) as port:
        result = probe_http(ProbeConfig(f"https://127.0.0.1:{port}", timeout_seconds=0.5))
    assert result["state"] == "error"


def test_expired_certificate_date_fails_closed() -> None:
    state, code = certificate_expiry_state(
        "Jan  1 00:00:00 2000 GMT", datetime(2026, 8, 18, tzinfo=timezone.utc)
    )
    assert (state, code) == ("failed", "CertificateExpired")


def test_legacy_tls_probe_rejects_a_server_that_accepts_tls_1_1(tmp_path: Path) -> None:
    key, cert = _certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = ssl.TLSVersion.TLSv1
            context.maximum_version = ssl.TLSVersion.TLSv1_1
        context.set_ciphers("ALL:@SECLEVEL=0")
    except (ssl.SSLError, ValueError):
        pytest.skip("local OpenSSL cannot host a TLS 1.1 fixture")
    context.load_cert_chain(cert, key)
    with _server(_QuietHandler, context) as server:
        result = probe_legacy_tls_rejection(ProbeConfig(f"https://localhost:{server.server_port}", ca_file=cert))
    if result["error_code"] == "LegacyProbeUnavailable":
        pytest.skip("local OpenSSL cannot probe TLS 1.1")
    assert result == {"op": "tls_minimum", "state": "failed", "error_code": "LegacyTLSAccepted"}
