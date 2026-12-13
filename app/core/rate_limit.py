"""In-memory fixed-window rate limits for abuse-prone endpoints.

Limits live in the API process: they reset on restart and are not shared between
workers or replicas. A multi-instance deployment needs a shared store (e.g. Redis).
"""

from collections.abc import Callable
from dataclasses import dataclass
import math
from threading import Lock
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict



class RateLimitSettings(BaseSettings):
    login_attempts_per_minute: int = Field(default=10, gt=0)
    github_imports_per_user_per_hour: int = Field(default=10, gt=0)
    # GitHub allows 60 anonymous requests per hour per IP; each import uses 2.
    github_imports_per_hour: int = Field(default=25, gt=0)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@dataclass
class _Window:
    started_at: float
    count: int


class FixedWindowRateLimiter:
    def __init__(self, limit: int, window_seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        if limit <= 0 or window_seconds <= 0:
            raise ValueError("Rate limit and window must be positive")
        self._limit = limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._windows: dict[str, _Window] = {}
        # Synchronous endpoints run in a thread pool, so access must be serialized.
        self._lock = Lock()

    def hit(self, key: str) -> float | None:
        """Count one request; return seconds to wait when the limit is exceeded."""
        now = self._clock()
        with self._lock:
            self._discard_expired(now)
            window = self._windows.get(key)
            if window is None:
                self._windows[key] = _Window(started_at=now, count=1)
                return None
            if window.count >= self._limit:
                return window.started_at + self._window_seconds - now
            window.count += 1
            return None

    def _discard_expired(self, now: float) -> None:
        expired = [key for key, window in self._windows.items() if now - window.started_at >= self._window_seconds]
        for key in expired:
            del self._windows[key]


@dataclass(frozen=True)
class RateLimiters:
    login: FixedWindowRateLimiter
    github_import_per_user: FixedWindowRateLimiter
    github_import_global: FixedWindowRateLimiter

    @classmethod
    def from_settings(cls, settings: RateLimitSettings) -> RateLimiters:
        return cls(
            login=FixedWindowRateLimiter(settings.login_attempts_per_minute, 60),
            github_import_per_user=FixedWindowRateLimiter(settings.github_imports_per_user_per_hour, 3600),
            github_import_global=FixedWindowRateLimiter(settings.github_imports_per_hour, 3600),
        )


def _too_many_requests(retry_after: float) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many requests; try again later",
        headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
    )


def get_rate_limiters(request: Request) -> RateLimiters:
    return request.app.state.rate_limiters


def limit_login(request: Request, limiters: Annotated[RateLimiters, Depends(get_rate_limiters)]) -> None:
    # Behind a reverse proxy this is the proxy's address unless Uvicorn trusts forwarded headers.
    client = request.client.host if request.client else "unknown"
    retry_after = limiters.login.hit(client)
    if retry_after is not None:
        raise _too_many_requests(retry_after)


def enforce_github_import_limit(limiters: RateLimiters, user_id: int) -> None:
    """Call only after input validation: invalid requests never reach GitHub."""
    retry_after = limiters.github_import_per_user.hit(str(user_id))
    if retry_after is None:
        retry_after = limiters.github_import_global.hit("all")
    if retry_after is not None:
        raise _too_many_requests(retry_after)
