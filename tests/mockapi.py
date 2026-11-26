"""Tiny stand-in for respx that works with httpx2.MockTransport.

    api = MockAPI("https://bb.example.com")
    route = api.get("/rest/api/1.0/projects").respond(json={...}, headers={...})
    route = api.get("/path").mock(side_effect=lambda request: httpx2.Response(...))
    client = BitbucketClient(..., transport=httpx2.MockTransport(api.handler))
    route.calls[0].request.headers["Authorization"]
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx2


class Route:
    def __init__(self, method: str, path: str):
        self.method = method
        self.path = path
        self.calls: list[SimpleNamespace] = []
        self._response: tuple[int, Any, dict | None] | None = None
        self._side_effect: Callable[[httpx2.Request], httpx2.Response] | None = None

    def respond(self, status_code: int = 200, json: Any = None, headers: dict | None = None) -> "Route":
        self._response = (status_code, json, headers)
        return self

    def mock(self, side_effect: Callable[[httpx2.Request], httpx2.Response]) -> "Route":
        self._side_effect = side_effect
        return self

    def matches(self, request: httpx2.Request) -> bool:
        if request.method != self.method:
            return False
        raw = request.url.raw_path.decode().split("?", 1)[0]
        return self.path in (raw, request.url.path)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(SimpleNamespace(request=request))
        if self._side_effect:
            return self._side_effect(request)
        status, body, headers = self._response or (200, None, None)
        return httpx2.Response(status, json=body, headers=headers)


class MockAPI:
    def __init__(self, base_url: str):
        self.base_path = urlsplit(base_url).path.rstrip("/")
        self.routes: list[Route] = []

    def _add(self, method: str, path: str) -> Route:
        route = Route(method, self.base_path + path)
        self.routes.insert(0, route)  # latest registration wins
        return route

    def get(self, path: str) -> Route:
        return self._add("GET", path)

    def post(self, path: str) -> Route:
        return self._add("POST", path)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        for route in self.routes:
            if route.matches(request):
                return route(request)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")
