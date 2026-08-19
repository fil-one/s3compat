"""Credential-free TLS and plaintext transport probes."""

from __future__ import annotations

import http.client
import socket
import ssl
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse


ALLOWED_HTTP_REJECTIONS = frozenset({400, 401, 403, 404, 405, 421, 426})
REDIRECTS = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class ProbeConfig:
    endpoint: str
    timeout_seconds: float = 5.0
    ca_file: Path | None = None


def _entry(op: str, state: str, code: str | None = None, **safe: object) -> dict:
    value = {"op": op, "state": state, **safe}
    if code:
        value["error_code"] = code
    return value


def _harness_error(exc: BaseException) -> bool:
    return isinstance(exc, (socket.gaierror, TimeoutError, socket.timeout, ConnectionRefusedError))


def certificate_expiry_state(not_after: str, now: datetime | None = None) -> tuple[str, str | None]:
    expiry = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return ("passed", None) if expiry > current else ("failed", "CertificateExpired")


def probe_tls(config: ProbeConfig) -> list[dict]:
    parsed = urlparse(config.endpoint)
    if parsed.scheme != "https" or not parsed.hostname:
        return [_entry("tls_trust", "failed", "HTTPSRequired")]
    context = ssl.create_default_context(cafile=str(config.ca_file) if config.ca_file else None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 443), config.timeout_seconds) as raw:
            with context.wrap_socket(raw, server_hostname=parsed.hostname) as tls:
                cert = tls.getpeercert()
                protocol = tls.version()
                cipher = tls.cipher()
    except ssl.SSLCertVerificationError as exc:
        return [
            _entry("tls_trust", "failed", "CertificateVerificationFailed"),
            _entry("tls_hostname", "failed", "CertificateVerificationFailed"),
        ]
    except Exception as exc:
        state = "error" if _harness_error(exc) else "failed"
        return [_entry("tls_trust", state, type(exc).__name__)]

    entries = [
        _entry("tls_trust", "passed"),
        _entry("tls_chain", "passed"),
        _entry("tls_hostname", "passed"),
    ]
    not_after = cert.get("notAfter")
    if not_after:
        state, code = certificate_expiry_state(not_after)
        entries.append(_entry("tls_expiry", state, code))
    else:
        entries.append(_entry("tls_expiry", "failed", "MissingCertificateExpiry"))
    allowed_protocols = {"TLSv1.2", "TLSv1.3"}
    entries.append(_entry("tls_version", "passed" if protocol in allowed_protocols else "failed",
                          None if protocol in allowed_protocols else "ProtocolBelowTLS12"))
    entries.append(_entry("tls_cipher_metadata", "passed" if cipher and cipher[0] else "failed",
                          None if cipher and cipher[0] else "MissingCipherMetadata"))
    entries.append(probe_legacy_tls_rejection(config))
    return entries


def probe_legacy_tls_rejection(config: ProbeConfig) -> dict:
    """Fail if the endpoint completes a TLS 1.0/1.1 handshake.

    The context deliberately disables certificate verification because trust and hostname
    are checked independently above. Local OpenSSL policy failures are harness errors, not
    evidence that the endpoint rejected a legacy protocol.
    """
    parsed = urlparse(config.endpoint)
    if not parsed.hostname:
        return _entry("tls_minimum", "error", "InvalidEndpoint")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = ssl.TLSVersion.TLSv1
            context.maximum_version = ssl.TLSVersion.TLSv1_1
        context.set_ciphers("ALL:@SECLEVEL=0")
    except (ssl.SSLError, ValueError):
        return _entry("tls_minimum", "error", "LegacyProbeUnavailable")
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 443), config.timeout_seconds) as raw:
            with context.wrap_socket(raw, server_hostname=parsed.hostname):
                return _entry("tls_minimum", "failed", "LegacyTLSAccepted")
    except ssl.SSLError as exc:
        local_failures = {"NO_CIPHERS_AVAILABLE", "NO_PROTOCOLS_AVAILABLE"}
        if getattr(exc, "reason", None) in local_failures:
            return _entry("tls_minimum", "error", "LegacyProbeUnavailable")
        return _entry("tls_minimum", "passed", "LegacyTLSRejected")
    except Exception as exc:
        return _entry("tls_minimum", "error" if _harness_error(exc) else "failed", type(exc).__name__)


def probe_http(config: ProbeConfig) -> dict:
    https = urlparse(config.endpoint)
    if not https.hostname:
        return _entry("http_rejection", "error", "InvalidEndpoint")
    port = https.port if https.port not in (None, 443) else 80
    conn = http.client.HTTPConnection(https.hostname, port, timeout=config.timeout_seconds)
    try:
        conn.request("GET", "/")
        response = conn.getresponse()
        response.read(1024)
    except Exception as exc:
        # A refused or immediately closed plaintext connection is acceptable.
        if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, http.client.RemoteDisconnected)):
            return _entry("http_rejection", "passed", "PlaintextRefused")
        return _entry("http_rejection", "error" if _harness_error(exc) else "failed", type(exc).__name__)
    finally:
        conn.close()
    if response.status in ALLOWED_HTTP_REJECTIONS:
        return _entry("http_rejection", "passed", f"HTTP{response.status}")
    if response.status in REDIRECTS:
        location = response.getheader("Location") or ""
        destination = urlparse(urljoin(f"http://{https.hostname}:{port}/", location))
        allowed_ports = {None, 443, https.port}
        if destination.scheme == "https" and destination.hostname == https.hostname and destination.port in allowed_ports:
            return _entry("http_rejection", "passed", "SameOriginHTTPSRedirect")
        return _entry("http_rejection", "failed", "UnsafeRedirect")
    return _entry("http_rejection", "failed", "PlaintextAccepted")


def run_transport_probes(config: ProbeConfig) -> list[dict]:
    return [*probe_tls(config), probe_http(config)]
