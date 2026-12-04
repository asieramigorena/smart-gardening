"""
api.py
HTTP front of the decision API (docs/contracts/decision_api.openapi.yaml):

    POST /v1/decisions      a node's recent readings → irrigation decision
    GET  /healthz           liveness, for the container's health check
    GET  /v1/openapi.yaml   the API description

Errors are application/problem+json (RFC 9457). Threads serve requests in parallel; nothing is kept
between them except the weather cache.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import logging
import signal
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import Environment, Metadata

from .contract import ContractError
from .decisions import DecisionService

LOG = logging.getLogger("decision-api")


class DecisionHandler(BaseHTTPRequestHandler):
    """Routes one HTTP request; the service and settings live on the server."""

    JSON = "application/json"
    PROBLEM = "application/problem+json"
    YAML = "application/yaml"
    server: DecisionServer

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload: dict, content_type: str = JSON) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), content_type)

    def _drain(self, length: int) -> None:
        """read and drop an unread body, so the client gets the answer instead of a reset connection"""
        left = min(length, self.server.meta["max_drain_bytes"])

        # a body beyond the cap is not worth reading: close the connection after answering
        if length > left:
            self.close_connection = True

        while left > 0:
            chunk = self.rfile.read(min(left, self.server.meta["drain_chunk_bytes"]))

            if not chunk:
                break

            left -= len(chunk)

    def _problem(self, status: HTTPStatus, title: str, detail: str) -> None:
        self._json(status, {"type": self.server.meta["problem_base"], "title": title, "status": int(status), "detail": detail},
                   self.PROBLEM)

    def do_GET(self) -> None:
        routes = self.server.meta["routes"]

        if self.path == routes["health"]:
            return self._json(HTTPStatus.OK, {"status": "ok", "version": self.server.service.version})

        if self.path == routes["openapi"]:
            return self._send(HTTPStatus.OK, self.server.openapi, self.YAML)

        return self._problem(HTTPStatus.NOT_FOUND, "Not found", f"no resource {self.path}")

    def do_POST(self) -> None:
        started = time.perf_counter()
        meta = self.server.meta

        length = int(self.headers.get("Content-Length") or 0)

        # one endpoint takes a body
        if self.path != meta["routes"]["decisions"]:
            self._drain(length)
            return self._problem(HTTPStatus.NOT_FOUND, "Not found", f"no resource {self.path}")

        if length > meta["max_body_bytes"]:
            self._drain(length)
            return self._problem(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Body too large",
                                 f"{length} bytes; the limit is {meta['max_body_bytes']}")

        if not (self.headers.get("Content-Type") or "").startswith(self.JSON):
            self._drain(length)
            return self._problem(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Unsupported media type", "send application/json")

        try:
            response = self.server.service.decide(json.loads(self.rfile.read(length) or b"null"))
        except json.JSONDecodeError as exc:
            return self._problem(HTTPStatus.BAD_REQUEST, "Body is not JSON", str(exc))
        except ContractError as exc:
            return self._problem(exc.status, exc.title, exc.detail)
        except Exception:
            LOG.exception("decision failed")
            return self._problem(HTTPStatus.INTERNAL_SERVER_ERROR, "Decision failed", "see the service logs")

        LOG.info("decision zone=%s device=%s rule=%r valve_s=%s in %.0f ms", response["zone"], response["device_id"],
                 response["rule"], response["valve_s"], 1000 * (time.perf_counter() - started))
        self._json(HTTPStatus.OK, response)

    def log_message(self, format: str, *args) -> None:
        LOG.debug("%s %s", self.address_string(), format % args)


class DecisionServer(ThreadingHTTPServer):
    """The HTTP server, holding the one DecisionService every request thread shares."""

    daemon_threads = True

    def __init__(self, host: str, port: int, service: DecisionService | None = None) -> None:
        self.meta = Metadata.load(__file__, "service")
        self.service = service or DecisionService()
        self.openapi = (self.service.contract.directory / self.meta["openapi_file"]).read_bytes()
        super().__init__((host, port), DecisionHandler)


def main() -> None:
    meta = Metadata.load(__file__, "service")
    logging.basicConfig(level=Environment.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = Environment.get("API_HOST", meta["host"])
    port = int(Environment.get("API_PORT", str(meta["port"])))
    server = DecisionServer(host, port)

    # docker stop sends SIGTERM: finish the requests in flight, then leave
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    LOG.info("decision API %s listening on %s:%s", server.service.version, host, port)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
