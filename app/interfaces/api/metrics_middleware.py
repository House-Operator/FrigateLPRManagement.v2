"""Pure-ASGI HTTP metrics (request count, duration, in-flight) for the API and UI pages."""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.observability import http_in_progress, http_request_duration, http_requests

# Not worth metering: Prometheus' own scrapes and the kubelet's probes would dominate.
_UNMETERED_PREFIXES = ("/metrics", "/health/")


def _route_template(scope: Scope) -> str:
    """Matched route template, e.g. ``/api/v1/plates/{plate_id}`` — never the raw path.

    FastAPI keeps nested routers un-flattened, so ``route.path`` is relative to the router
    (``/plates/{plate_id}``). The router prefix is recovered from the request path itself: the
    route can only have matched if that prefix was literally present, so it is a fixed string.
    """
    path = getattr(scope.get("route"), "path", None)
    if not isinstance(path, str):
        return "unmatched"
    if path == "/" or ":path}" in path:  # root or catch-all: no reliable prefix split
        return path
    route_segments = [s for s in path.split("/") if s]
    actual_segments = [s for s in str(scope.get("path", "")).split("/") if s]
    prefix = actual_segments[: len(actual_segments) - len(route_segments)]
    return "/" + "/".join(prefix) + path if prefix else path


class HttpMetricsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path", "").startswith(_UNMETERED_PREFIXES):
            await self.app(scope, receive, send)
            return

        status = 500  # stays 500 if the app raises before sending a response
        start = time.perf_counter()
        http_in_progress.inc()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            http_in_progress.dec()
            method = scope.get("method", "GET")
            route = _route_template(scope)
            http_requests.labels(method, route, str(status)).inc()
            http_request_duration.labels(method, route).observe(time.perf_counter() - start)
