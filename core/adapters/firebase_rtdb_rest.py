"""Realtime Database over REST, authenticated as a Firebase USER.

firebase_admin's `db.reference()` only works with admin (service-account)
credentials. An app that signs in as a user (e.g. TrueVAR Lite: an operator
signs in with Google) talks to the same database through its REST API,
`<db>/<path>.json?auth=<Firebase ID token>`, so the database's security
rules apply to it.

RestReference mirrors the part of firebase_admin.db.Reference the core uses
(get / set / update / delete / child), so callers don't care which one
they hold. All calls are blocking: run them in a thread.
"""
from __future__ import annotations

import json
from typing import Any, Callable
from urllib.parse import quote

import requests

TIMEOUT = 15  # seconds


class RtdbError(RuntimeError):
    pass


class RestReference:
    def __init__(self, database_url: str, path: str, token_provider: Callable[[], str],
                 session: requests.Session | None = None):
        self._base = database_url.rstrip("/")
        self.path = "/".join(p for p in path.strip("/").split("/") if p)
        self._token = token_provider
        self._http = session or requests.Session()

    @property
    def key(self) -> str | None:
        return self.path.rsplit("/", 1)[-1] if self.path else None

    def child(self, path: str) -> "RestReference":
        return RestReference(self._base, f"{self.path}/{path}", self._token, self._http)

    def _url(self) -> str:
        return f"{self._base}/{quote(self.path, safe='/')}.json"

    def _call(self, method: str, body: Any = None) -> Any:
        kwargs = {"params": {"auth": self._token()}, "timeout": TIMEOUT}
        if body is not None:
            kwargs["data"] = json.dumps(body, default=str)
            kwargs["headers"] = {"Content-Type": "application/json"}
        resp = self._http.request(method, self._url(), **kwargs)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("error", resp.text)
            except ValueError:
                detail = resp.text
            raise RtdbError(f"RTDB {method} /{self.path}: {resp.status_code} {detail}")
        return resp.json() if resp.content else None

    def get(self) -> Any:
        return self._call("GET")

    def set(self, value: Any) -> None:
        self._call("PUT", value)

    def update(self, value: dict) -> None:
        if not isinstance(value, dict) or not value:
            raise ValueError("update() needs a non-empty dict")
        self._call("PATCH", value)

    def delete(self) -> None:
        self._call("DELETE")
