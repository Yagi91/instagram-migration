"""Optional outbound HTTP/HTTPS proxy support and DNS-rebinding / SSRF validation."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import socket
import time
from typing import Optional
from urllib.parse import urlparse, urlunparse

import httpx

from app.core.exceptions import UntrustedEndpointError

_URL_CREDS_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)


def sanitize_url_for_logs(url: Optional[str]) -> str:
    """Strip embedded username:password credentials from any URL before logging or UI display."""
    if not url:
        return ""
    return _URL_CREDS_RE.sub(r"\1[REDACTED]@", url)


def validate_proxy_url(proxy_url: str) -> str:
    """Validate an optional outbound HTTP/HTTPS proxy URL."""
    cleaned = proxy_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Outbound proxy URL must start with http:// or https://")
    if not parsed.hostname:
        raise ValueError("Outbound proxy URL must specify a hostname or IP address.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in outbound proxy URL: {exc}") from exc
    return cleaned


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


@dataclass(frozen=True, slots=True)
class ValidatedEndpoint:
    """Result of validating an HTTPS URL and resolving its public IP against DNS rebinding."""

    original_url: str
    hostname: str
    port: int
    pinned_ip: Optional[str]


def validate_and_resolve_https_url(
    url: str,
    *,
    allowed_hosts: Optional[frozenset[str]] = None,
    allow_private: bool = False,
    resolve_dns: bool = True,
) -> ValidatedEndpoint:
    """Validate an external HTTPS URL against SSRF, host spoofing, and DNS rebinding.

    Enforces:
    - HTTPS scheme only
    - No embedded userinfo (prevents https://trusted.com@evil.com)
    - Standard port 443 when allowed_hosts is specified
    - Exact hostname allowlist check if provided
    - Resolves DNS and asserts ALL returned A/AAAA addresses are globally routable public IPs
    """
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise UntrustedEndpointError(
            f"Refused non-HTTPS endpoint (scheme={parsed.scheme!r})."
        )
    if parsed.username is not None or parsed.password is not None:
        raise UntrustedEndpointError("Refused endpoint URL containing embedded userinfo.")
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise UntrustedEndpointError(f"Refused invalid port in URL: {exc}") from exc

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise UntrustedEndpointError("Refused endpoint URL without a valid hostname.")

    if allowed_hosts is not None:
        if port != 443:
            raise UntrustedEndpointError(
                f"Refused non-standard HTTPS port {port} for trusted endpoint '{hostname}'."
            )
        if hostname not in allowed_hosts:
            raise UntrustedEndpointError(
                f"Refused untrusted host '{hostname}'. Allowed: {', '.join(sorted(allowed_hosts))}."
            )

    pinned_ip: Optional[str] = None
    if not allow_private:
        if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local") or hostname.endswith(".internal"):
            raise UntrustedEndpointError(
                f"Refused local/internal hostname '{hostname}'."
            )
        # If literal IP is passed in URL, validate directly
        try:
            if _is_disallowed_ip(hostname):
                raise UntrustedEndpointError(
                    f"Refused private/internal IP address '{hostname}'."
                )
            pinned_ip = hostname
        except ValueError:
            # Hostname is a domain name; resolve via DNS if requested
            if resolve_dns:
                try:
                    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
                except socket.gaierror as exc:
                    raise UntrustedEndpointError(
                        f"Could not resolve hostname '{hostname}': {exc}"
                    ) from exc
                if not infos:
                    raise UntrustedEndpointError(f"DNS returned no addresses for '{hostname}'.")
                for info in infos:
                    addr = info[4][0]
                    if _is_disallowed_ip(addr):
                        raise UntrustedEndpointError(
                            f"Refused endpoint '{hostname}' resolving to private/internal IP {addr} (DNS rebinding guard)."
                        )
                pinned_ip = infos[0][4][0]

    return ValidatedEndpoint(
        original_url=cleaned,
        hostname=hostname,
        port=port,
        pinned_ip=pinned_ip,
    )


def build_pinned_request_target(endpoint: ValidatedEndpoint) -> tuple[str, dict[str, str], dict[str, object]]:
    """Build URL, Host header, and TLS SNI extension pinned to the validated IP (anti-DNS-rebinding)."""
    if not endpoint.pinned_ip:
        return endpoint.original_url, {}, {}
    parsed = urlparse(endpoint.original_url)
    ip_host = f"[{endpoint.pinned_ip}]" if ":" in endpoint.pinned_ip else endpoint.pinned_ip
    netloc = f"{ip_host}:{endpoint.port}" if endpoint.port != 443 else ip_host
    pinned_url = urlunparse(parsed._replace(netloc=netloc))
    host_header = (
        f"{endpoint.hostname}:{endpoint.port}"
        if endpoint.port != 443
        else endpoint.hostname
    )
    return pinned_url, {"Host": host_header}, {"sni_hostname": endpoint.hostname}


def build_outbound_client(
    *,
    proxy_url: Optional[str] = None,
    timeout_seconds: float = 30.0,
    write_timeout_seconds: float = 300.0,
    read_timeout_seconds: float = 120.0,
) -> httpx.Client:
    """Create a hardened outbound httpx.Client with optional standard HTTP/HTTPS proxy.

    Functions without a proxy by default, never follows redirects automatically
    (prevents credential leaks across hosts), and never silently changes routes.
    """
    kwargs: dict[str, object] = {
        "timeout": httpx.Timeout(
            connect=min(timeout_seconds, 30.0),
            read=read_timeout_seconds,
            write=write_timeout_seconds,
            pool=15.0,
        ),
        "follow_redirects": False,
    }
    if proxy_url:
        kwargs["proxy"] = validate_proxy_url(proxy_url)
    return httpx.Client(**kwargs)  # type: ignore[arg-type]


def test_proxy_connection(
    proxy_url: str,
    *,
    timeout_seconds: float = 15.0,
    test_url: str = "https://www.instagram.com/",
    client: Optional[httpx.Client] = None,
) -> dict[str, object]:
    """Test an outbound HTTP/HTTPS proxy cleanly and return sanitized diagnostics."""
    validated = validate_proxy_url(proxy_url)
    safe_proxy = sanitize_url_for_logs(validated)
    started = time.monotonic()

    http_client = client or build_outbound_client(
        proxy_url=validated,
        timeout_seconds=timeout_seconds,
        read_timeout_seconds=timeout_seconds,
        write_timeout_seconds=timeout_seconds,
    )
    close_after = client is None
    try:
        resp = http_client.head(test_url)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "ok": resp.status_code < 500,
            "proxy": safe_proxy,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "message": f"Proxy reachable (HTTP {resp.status_code} in {latency_ms} ms).",
        }
    except httpx.HTTPError as exc:
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        safe_err = sanitize_url_for_logs(str(exc))
        return {
            "ok": False,
            "proxy": safe_proxy,
            "status_code": None,
            "latency_ms": latency_ms,
            "message": f"Proxy connection failed: {safe_err}",
        }
    finally:
        if close_after:
            http_client.close()
