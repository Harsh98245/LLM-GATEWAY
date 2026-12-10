"""SSRF protection: provider base URLs must match an explicit allowlist."""

from __future__ import annotations

from urllib.parse import urlsplit


class UnsafeURLError(ValueError):
    """Raised when a URL is not on the allowlist or is malformed."""


def _parts(url: str) -> tuple[str, str, int, str]:
    split = urlsplit(url.strip())
    scheme = split.scheme.lower()
    if scheme not in {"http", "https"}:
        raise UnsafeURLError(f"scheme not allowed: {scheme or '(none)'}")
    if split.username or split.password or "@" in split.netloc:
        raise UnsafeURLError("credentials in URL are not allowed")
    host = (split.hostname or "").lower().rstrip(".")
    if not host:
        raise UnsafeURLError("URL has no host")
    try:
        port = split.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError("invalid port") from exc
    if split.query or split.fragment:
        raise UnsafeURLError("query strings and fragments are not allowed in base URLs")
    path = split.path.rstrip("/")
    if ".." in path.split("/"):
        raise UnsafeURLError("path traversal is not allowed")
    return scheme, host, port, path


def validate_base_url(url: str, allowlist: list[str]) -> str:
    """Return the normalised URL if it matches an allowlist entry, else raise UnsafeURLError.

    Matching is exact on scheme, host and port, and the path must start with the allowed
    path at a segment boundary. Suffix tricks such as ``api.anthropic.com.evil.test`` or
    ``api.anthropic.com@evil.test`` therefore fail.
    """
    scheme, host, port, path = _parts(url)
    for entry in allowlist:
        a_scheme, a_host, a_port, a_path = _parts(entry)
        if (scheme, host, port) != (a_scheme, a_host, a_port):
            continue
        if path == a_path or path.startswith(a_path + "/"):
            return f"{scheme}://{host}:{port}{path}"
    raise UnsafeURLError(f"base URL not on allowlist: {url}")
