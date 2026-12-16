"""Polite HTTP client: honest User-Agent, per-host concurrency + spacing, retries with backoff.

Shared limits are process-wide so parallel agents can't overload a host together.
We never bypass access controls: 401/403 are returned to the caller, not retried around.
"""

from __future__ import annotations

import random
import threading
import time
import urllib.robotparser
from typing import Callable
from urllib.parse import urlsplit

import httpx

RETRY_STATUSES = {429, 500, 502, 503, 504}

_host_locks: dict[str, threading.BoundedSemaphore] = {}
_host_last: dict[str, float] = {}
_registry_lock = threading.Lock()
_robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}


class HttpError(Exception):
    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.url = url


class HttpClient:
    def __init__(self, cfg: dict, on_retry: Callable[[], None] | None = None):
        http_cfg = cfg.get("http", {})
        cm = cfg.get("sources", {}).get("career_monitoring", {})
        self.user_agent = http_cfg.get("user_agent", "OpportunityRadar/0.1")
        self.max_retries = int(http_cfg.get("max_retries", 3))
        self.per_host = int(cm.get("per_host_concurrency", 3))
        self.min_gap = float(cm.get("min_seconds_between_requests_per_host", 0.4))
        self.on_retry = on_retry
        self.client = httpx.Client(
            timeout=float(http_cfg.get("timeout_seconds", 20)),
            headers={"User-Agent": self.user_agent, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
            follow_redirects=True,
        )

    # -- per-host throttling
    def _sem(self, host: str) -> threading.BoundedSemaphore:
        with _registry_lock:
            if host not in _host_locks:
                _host_locks[host] = threading.BoundedSemaphore(self.per_host)
            return _host_locks[host]

    def _space(self, host: str) -> None:
        with _registry_lock:
            now = time.monotonic()
            wait = _host_last.get(host, 0) + self.min_gap - now
            _host_last[host] = max(now, _host_last.get(host, 0) + self.min_gap)
        if wait > 0:
            time.sleep(wait)

    def request(self, method: str, url: str, *, ok_statuses: tuple[int, ...] = (200,), **kw) -> httpx.Response:
        host = urlsplit(url).netloc.lower()
        attempt = 0
        while True:
            with self._sem(host):
                self._space(host)
                try:
                    resp = self.client.request(method, url, **kw)
                    err: Exception | None = None
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    resp, err = None, exc
            if resp is not None and resp.status_code in ok_statuses:
                return resp
            retryable = err is not None or (resp is not None and resp.status_code in RETRY_STATUSES)
            if not retryable or attempt >= self.max_retries:
                if err is not None:
                    raise err
                raise HttpError(resp.status_code, url)
            attempt += 1
            if self.on_retry:
                self.on_retry()
            delay = min(30.0, (2**attempt) * 0.5 + random.uniform(0, 0.5))
            if resp is not None and resp.headers.get("Retry-After", "").isdigit():
                delay = min(120.0, float(resp.headers["Retry-After"]))
            time.sleep(delay)

    def get_json(self, url: str, **kw):
        return self.request("GET", url, **kw).json()

    def get_text(self, url: str, **kw) -> str:
        return self.request("GET", url, **kw).text

    def allowed_by_robots(self, url: str) -> bool:
        """robots.txt check for HTML page fetches (public JSON APIs are documented for programmatic use)."""
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        with _registry_lock:
            cached = _robots_cache.get(base, "missing")
        if cached == "missing":
            rp: urllib.robotparser.RobotFileParser | None = urllib.robotparser.RobotFileParser()
            try:
                r = self.client.get(base + "/robots.txt", timeout=10)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:
                    rp = None  # no robots.txt (or inaccessible) => allowed
            except httpx.HTTPError:
                rp = None
            with _registry_lock:
                _robots_cache[base] = rp
            cached = rp
        return True if cached is None else cached.can_fetch(self.user_agent, url)

    def close(self) -> None:
        self.client.close()
