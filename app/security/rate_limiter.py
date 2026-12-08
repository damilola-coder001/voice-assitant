import os
import time
from collections import defaultdict
from typing import Dict, List, Tuple
from fastapi import HTTPException, Request, status
from starlette.requests import HTTPConnection

from app.config import settings

# shortcut: counts live in one process, so each Vercel instance counts separately; move to Redis when limits must be exact.
class InMemoryRateLimiter:
    """Sliding-window in-memory rate limiter per IP/client."""

    def __init__(self, requests_per_minute: int = 120):
        self.requests_per_minute = requests_per_minute
        self.window_seconds = 60
        self.requests: Dict[str, List[Tuple[float, int]]] = defaultdict(list)

    def is_allowed(self, key: str, max_requests: int = None, window_seconds: int = None, cost: int = 1) -> bool:
        max_requests = max_requests or self.requests_per_minute
        window_seconds = window_seconds or self.window_seconds
        now = time.time()
        window_start = now - window_seconds

        # Clean old timestamps
        history = [(t, c) for t, c in self.requests[key] if t > window_start]
        self.requests[key] = history

        if sum(c for _, c in history) + cost > max_requests:
            return False

        self.requests[key].append((now, cost))
        return True

    def reset(self) -> None:
        """Clear all recorded request history (useful for test isolation)."""
        self.requests.clear()

rate_limiter = InMemoryRateLimiter(settings.RATE_LIMIT_REQUESTS_PER_MINUTE)

VOICE_LIMIT_MESSAGE = "You've reached the usage limit for now. Please try again later."

def client_ip(conn: HTTPConnection) -> str:
    """Caller's address. Proxy headers are trusted only on Vercel, which overwrites them."""
    if os.environ.get("VERCEL") and conn.headers.get("x-real-ip"):
        return conn.headers["x-real-ip"]
    return conn.client.host if conn.client else "unknown"

def allow_voice_call(conn: HTTPConnection, kind: str) -> bool:
    """Per-network limit on calls that cost provider credits, shared by HTTP and WebSocket."""
    key = f"{client_ip(conn)}:{kind}"
    return rate_limiter.is_allowed(f"{key}:minute", settings.IP_TURNS_PER_MINUTE, 60) and rate_limiter.is_allowed(
        f"{key}:day", settings.IP_TURNS_PER_DAY, 86400
    )

def check_voice_call(request: Request, kind: str) -> None:
    if not allow_voice_call(request, kind):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=VOICE_LIMIT_MESSAGE)

async def check_rate_limit(request: Request, max_requests: int = None, window: int = 60, key_suffix: str = ""):
    """Dependency or function to verify client rate limit scoped by IP and route."""
    path = request.scope.get("path", getattr(request.url, "path", "/"))
    key = f"{client_ip(request)}:{path}"
    if key_suffix:
        key += f":{key_suffix}"

    if not rate_limiter.is_allowed(key, max_requests, window):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please slow down your requests.",
        )
