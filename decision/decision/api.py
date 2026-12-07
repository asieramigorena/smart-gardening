"""Client of the decision API (ML/src/service/README.md), with the standard library only.

Every failure raises DecisionApiError; the caller never irrigates on one. `transient` tells a
failure worth retrying at the next cycle (5xx, timeout, connection refused) from a request the
API will keep refusing until someone fixes the data or the configuration (4xx).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

MAX_RESPONSE_BYTES = 1024 * 1024


class DecisionApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None, problem: Any = None, transient: bool):
        super().__init__(message)
        self.status = status
        self.problem = problem
        self.transient = transient

    def fields(self) -> dict[str, Any]:
        return {"status": self.status, "problem": self.problem, "transient": self.transient, "error": str(self)}


class DecisionApi:
    def __init__(self, base_url: str, timeout_s: float = 30.0, urlopen: Callable[..., Any] = urllib.request.urlopen):
        self.url = f"{base_url.rstrip('/')}/v1/decisions"
        self.timeout_s = timeout_s
        self._urlopen = urlopen

    def decide(self, request: dict[str, Any]) -> dict[str, Any]:
        http_request = urllib.request.Request(
            self.url,
            data=json.dumps(request, separators=(",", ":")).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with self._urlopen(http_request, timeout=self.timeout_s) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            problem = _problem(exc)
            transient = exc.code >= 500
            title = problem.get("title") if isinstance(problem, dict) else None
            raise DecisionApiError(
                f"decision API answered {exc.code}" + (f": {title}" if title else ""),
                status=exc.code, problem=problem, transient=transient,
            ) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise DecisionApiError(f"decision API unreachable: {reason}", transient=True) from exc

        if len(body) > MAX_RESPONSE_BYTES:
            raise DecisionApiError("decision API response is too large", status=200, transient=True)
        try:
            decision = json.loads(body)
        except ValueError as exc:
            raise DecisionApiError("decision API response is not JSON", status=200, transient=True) from exc
        if not isinstance(decision, dict):
            raise DecisionApiError("decision API response is not a JSON object", status=200, transient=True)
        return decision


def _problem(exc: urllib.error.HTTPError) -> Any:
    """The application/problem+json body (RFC 9457), or the text if it is not JSON."""
    try:
        raw = exc.read(64 * 1024)
    except OSError:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:1000]
