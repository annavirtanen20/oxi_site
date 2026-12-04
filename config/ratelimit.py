"""Simple cache-backed fixed-window rate limiter for public form POSTs."""

from django.conf import settings
from django.core.cache import cache


def client_ip(request) -> str:
    # Behind a single reverse proxy (Caddy), the proxy appends the real peer IP
    # to X-Forwarded-For, so the rightmost entry cannot be spoofed by the client.
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR", "") or "unknown"


def is_rate_limited(request, scope: str, *, limit: int, window: int) -> bool:
    """Return True once `request`'s IP exceeds `limit` hits within `window` seconds."""
    if not getattr(settings, "RATE_LIMIT_ENABLED", True):
        return False
    key = f"rl:{scope}:{client_ip(request)}"
    if cache.add(key, 1, timeout=window):
        return False
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=window)
        return False
    return count > limit
