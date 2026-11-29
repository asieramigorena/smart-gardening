"""
serve.py
Serves the local dashboard.

    .venv/bin/python ML/dashboard/serve.py            # http://localhost:8765, opens the browser
    .venv/bin/python ML/dashboard/serve.py --port 9000 --no-open

Static files come from web/; /data/ maps to data/dashboard/app/ (built by
ML/dashboard/build_dashboard_data.py). The Controller tab calls two JSON
endpoints that run the behavior tree in this process (inference.py):

    /api/options   sites, beds and the tunable controller settings
    /api/infer     ?site=&bed=&time=&theta=&fault=&outage_hours=&hours_since_irrigation=&<setting>=

The map and chart tabs need only the standard library; the Controller tab
needs the project virtualenv (pandas, numpy, pyarrow).

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
import json
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


class Dashboard:
    """Where the files are, and the inference engine, created on first use so the static tabs never need it."""

    WEB = Path(__file__).resolve().parent / "web"
    DATA = Path(__file__).resolve().parents[2] / "data" / "dashboard" / "app"
    META_FILE = "meta.json"
    HOST = "127.0.0.1"
    DEFAULT_PORT = 8765
    OPEN_DELAY_S = 0.5

    data = DATA
    _engine = None
    _lock = threading.Lock()

    @classmethod
    def engine(cls):
        with cls._lock:

            # importing inference pulls in pandas: only the Controller tab pays for it
            if cls._engine is None:
                from inference import InferenceEngine
                cls._engine = InferenceEngine(cls.data)

            return cls._engine


class Handler(SimpleHTTPRequestHandler):
    DATA_ROUTE = "/data/"
    API_ROUTE = "/api/"
    OPTIONS_ROUTE = "/api/options"
    INFER_ROUTE = "/api/infer"
    MISSING = "missing"

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]

        # /data/ is served from the built data folder, never outside it
        if clean.startswith(self.DATA_ROUTE):
            target = (Dashboard.data / clean[len(self.DATA_ROUTE):]).resolve()
            return str(target) if Dashboard.data in target.parents else str(Dashboard.data / self.MISSING)

        return super().translate_path(path)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)

        if parts.path.startswith(self.API_ROUTE):
            return self.api(parts.path, dict(parse_qsl(parts.query)))

        return super().do_GET()

    def api(self, route: str, query: dict) -> None:

        # every failure becomes a JSON error with a status the tab can explain
        try:
            if route == self.OPTIONS_ROUTE:
                return self.reply(HTTPStatus.OK, Dashboard.engine().options())

            if route == self.INFER_ROUTE:
                return self.reply(HTTPStatus.OK, Dashboard.engine().infer(query))

            return self.reply(HTTPStatus.NOT_FOUND, {"error": f"no endpoint {route}"})
        except ImportError as exc:
            return self.reply(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"error": f"the controller needs the project virtualenv ({exc.name} is missing): "
                                        "run the server with .venv/bin/python"})
        except (ValueError, KeyError) as exc:
            return self.reply(HTTPStatus.BAD_REQUEST, {"error": str(exc).strip("'\"")})
        except Exception as exc:
            traceback.print_exc()
            return self.reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, allow_nan=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=Dashboard.DEFAULT_PORT)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--data", type=Path, default=Dashboard.DATA,
                        help="folder with meta.json and the series files")
    args = parser.parse_args()
    Dashboard.data = args.data.resolve()

    # nothing to show before the builder has run
    if not (Dashboard.data / Dashboard.META_FILE).exists():
        raise SystemExit(f"No data in {Dashboard.data}. Run: python ML/dashboard/build_dashboard_data.py")

    server = ThreadingHTTPServer((Dashboard.HOST, args.port), lambda *a, **k: Handler(*a, directory=str(Dashboard.WEB), **k))
    url = f"http://localhost:{args.port}/"
    print(f"Dashboard at {url}  (Ctrl+C to stop)")

    if not args.no_open:
        threading.Timer(Dashboard.OPEN_DELAY_S, webbrowser.open, [url]).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
