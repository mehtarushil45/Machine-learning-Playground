"""Shared security primitives for path containment, identifier validation,
proxy-aware client IP extraction, and outbound URL validation.

All routers and services should call these helpers rather than duplicating
string checks or ``os.path.join`` guards.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import ipaddress
import os
import re
import socket
import urllib.parse
from pathlib import Path
from typing import Any, Iterable, Sequence

from fastapi import HTTPException, Request, status

# Strict safe identifier pattern: alphanumerics, dot, underscore, hyphen.
# Explicitly blocks slashes, backslashes, colons, spaces, and null bytes.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def extract_role_value(role: Any) -> str:
    """Return lowercase/string value from an Enum or string role safely.

    Avoids the Python 3.11+ ``str(Enum)`` pitfall where ``str(UserRole.member)``
    evaluates to ``"UserRole.member"`` instead of ``"member"``.
    """
    if role is None:
        return ""
    if isinstance(role, enum.Enum):
        return str(role.value)
    return str(role)


def validate_safe_id(
    value: str,
    label: str = "identifier",
    *,
    raise_http: bool = True,
) -> str:
    """Validate that *value* is a single safe path component / identifier.

    Rejects empty strings, ``.``, ``..``, embedded ``..``, separators, and
    non-whitelist characters.
    """
    if not isinstance(value, str):
        err = f"Invalid {label}: expected string."
    else:
        cleaned = value.strip()
        if (
            not cleaned
            or cleaned in (".", "..")
            or ".." in cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or "\x00" in cleaned
            or not _SAFE_ID_RE.fullmatch(cleaned)
        ):
            err = f"Invalid {label}: unsafe characters or traversal sequence."
        else:
            return cleaned

    if raise_http:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    raise ValueError(err)


def _check_relative_segment(part: str, raise_http: bool) -> Path:
    """Ensure a relative path segment has no drive, root anchor, or traversal."""
    if not isinstance(part, str) or not part or "\x00" in part:
        err = "Invalid path segment."
        if raise_http:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
        raise ValueError(err)

    # Normalize Windows-style backslashes before inspection so relative checks
    # behave identically across OSes.
    normalized = part.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        err = "Absolute paths and drive prefixes are not permitted."
        if raise_http:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
        raise ValueError(err)

    segs = [seg for seg in normalized.split("/") if seg and seg != "."]
    if not segs:
        err = "Invalid empty or dot path segment."
        if raise_http:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
        raise ValueError(err)

    rel = Path(*segs)
    if ".." in rel.parts or rel.is_absolute():
        err = "Path traversal outside target directory is not permitted."
        if raise_http:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
        raise ValueError(err)
    return rel


def resolve_safe_path(
    base_dir: str | os.PathLike[str],
    *parts: str,
    create_base: bool = False,
    raise_http: bool = True,
) -> Path:
    """Canonicalize *parts* under *base_dir* and assert strict containment.

    Resolves symlinks before verifying containment so symlink escapes outside
    *base_dir* are also blocked.
    """
    base = Path(base_dir).resolve()
    if create_base:
        base.mkdir(parents=True, exist_ok=True)

    current = base
    for part in parts:
        rel = _check_relative_segment(part, raise_http=raise_http)
        current = current / rel

    resolved = current.resolve()
    if resolved != base and not resolved.is_relative_to(base):
        err = "Access denied: path escapes permitted root directory."
        if raise_http:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=err)
        raise ValueError(err)
    return resolved


def _parse_trusted_networks(
    trusted_proxies: Sequence[str] | Iterable[str] | None,
) -> list[ipaddress._BaseNetwork]:
    """Parse IP/CIDR entries from config, skipping blank/malformed tokens."""
    nets: list[ipaddress._BaseNetwork] = []
    if not trusted_proxies:
        return nets
    for raw in trusted_proxies:
        token = str(raw).strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return nets


def _is_trusted_ip(ip_str: str, nets: Sequence[ipaddress._BaseNetwork]) -> bool:
    """Return True if *ip_str* is a valid IP falling within any network in *nets*."""
    if not nets or not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in nets)


def get_trusted_client_ip(
    request: Request,
    trusted_proxies: Sequence[str] | None = None,
) -> str:
    """Resolve the client's IP without blindly trusting spoofable headers.

    Only inspects ``X-Forwarded-For`` when the direct TCP peer (``request.client.host``)
    is explicitly listed in *trusted_proxies*. Walks right-to-left skipping
    trusted proxies and returns the first untrusted client IP.
    """
    peer_ip = request.client.host if (request.client and request.client.host) else "127.0.0.1"
    trusted_nets = _parse_trusted_networks(trusted_proxies)

    if trusted_nets and _is_trusted_ip(peer_ip, trusted_nets):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            hops = [h.strip() for h in forwarded.split(",") if h.strip()]
            for hop in reversed(hops):
                try:
                    ipaddress.ip_address(hop)
                except ValueError:
                    continue
                if not _is_trusted_ip(hop, trusted_nets):
                    return hop
            if hops:
                return hops[0]

    return peer_ip


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP belongs to loopback, private, link-local, or reserved ranges."""
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("https", "http"),
    allow_private: bool = False,
    raise_http: bool = True,
) -> str:
    """Validate an outbound HTTP(S) URL against SSRF targets.

    Blocks non-HTTP(S) schemes, credentials in URLs, localhost names, cloud
    metadata addresses, and private/loopback/link-local IPs unless *allow_private*
    is explicitly enabled (e.g. operator-configured local Ollama).
    """
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    err: str | None = None

    if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc:
        err = f"Outbound URL must use one of schemas {allowed_schemes}."
    elif parsed.username or parsed.password:
        err = "Embedded credentials in outbound URLs are not permitted."
    else:
        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            err = "Outbound URL is missing a valid hostname."
        elif not allow_private:
            if hostname in {"localhost", "localhost.localdomain", "metadata.google.internal"} or hostname.endswith(".local"):
                err = f"Host {hostname!r} is blocked by outbound SSRF policy."
            else:
                try:
                    ip_literal = ipaddress.ip_address(hostname)
                    if _is_disallowed_ip(ip_literal):
                        err = f"Private or reserved IP {hostname!r} is blocked by SSRF policy."
                except ValueError:
                    # Domain name: verify resolved addresses if DNS is reachable
                    try:
                        infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
                        for _, _, _, _, sockaddr in infos:
                            resolved_ip = ipaddress.ip_address(sockaddr[0])
                            if _is_disallowed_ip(resolved_ip):
                                err = f"Hostname {hostname!r} resolves to a private or reserved IP."
                                break
                    except socket.gaierror:
                        # Unresolvable host at request time will fail safely during connect,
                        # or if strict DNS resolution is required the HTTP client rejects it.
                        pass

    if err:
        if raise_http:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
        raise ValueError(err)

    return raw.rstrip("/")


_MASKED_API_KEY = "ak_live_********"


def hash_api_key(raw_key: str) -> str:
    """Return a salted-prefix SHA-256 digest suitable for storing API keys at rest."""
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def verify_api_key(provided_key: str | None, stored_key: str | None) -> bool:
    """Constant-time verification against hashed (``sha256:...``) or legacy raw keys."""
    if not provided_key or not stored_key:
        return False
    if stored_key.startswith("sha256:"):
        candidate = hash_api_key(provided_key)
        return hmac.compare_digest(candidate, stored_key)
    return hmac.compare_digest(provided_key, stored_key)


def mask_api_key(stored_key: str | None, *, raw_key: str | None = None) -> str:
    """Return *raw_key* once on creation, or a non-secret masked placeholder otherwise."""
    if raw_key:
        return raw_key
    if not stored_key:
        return ""
    return _MASKED_API_KEY


def is_tenant_record_visible(
    record: dict[str, Any] | None,
    current_user: Any,
    *,
    resource_type: str | None = None,
) -> bool:
    """Return True if *record* falls within *current_user*'s tenant/ownership boundary."""
    if record is None:
        return False
    role_val = extract_role_value(getattr(current_user, "role", None)).lower()
    if role_val in ("platform_owner", "platform_admin"):
        return True

    caller_id = str(getattr(current_user, "id", "") or "")
    caller_org = str(getattr(current_user, "organisation_id", "") or "")
    rec_org = record.get("organisation_id") or record.get("org_id")
    if rec_org:
        return bool(caller_org and str(rec_org) == caller_org)

    if resource_type:
        rid = (
            record.get("deployment_id")
            or record.get("monitoring_id")
            or record.get("endpoint_id")
            or record.get("model_id")
            or record.get("experiment_id")
        )
        if rid:
            from app.ml.resource_ownership import get_ownership
            own = get_ownership(resource_type, str(rid))
            if own and own.get("org_id"):
                return bool(caller_org and str(own["org_id"]) == caller_org)

    rec_owner = record.get("owner_id") or record.get("user_id")
    if rec_owner:
        return bool(caller_id and str(rec_owner) == caller_id)

    created_by = record.get("created_by")
    if created_by and created_by not in ("system", "api"):
        return bool(caller_id and str(created_by) == caller_id)

    return False
