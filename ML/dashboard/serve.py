"""Serve the local dashboard.

    .venv/bin/python ML/dashboard/serve.py            # http://localhost:8765, opens the browser
    .venv/bin/python ML/dashboard/serve.py --port 9000 --no-open

Static files come from web/; /data/ maps to data/dashboard/app/ (built by
ML/dashboard/build_dashboard_data.py). The Controller tab calls two JSON
endpoints that run the behavior tree in this process (inference.py):

    /api/options   sites, beds and the tunable controller settings
    /api/infer     ?site=&bed=&time=&theta=&fault=&outage_hours=&hours_since_irrigation=&<setting>=

The map and chart tabs need only the standard library; the Controller tab
needs the project virtualenv (pandas, numpy, scikit-learn for the baseline).
"""
from __future__ import annotations

import argparse
import json
import threading
import traceback
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
DATA = HERE.parents[1] / "data" / "dashboard" / "app"

_engine = None
_engine_lock = threading.Lock()


def engine():
    """The inference engine, created on first use so the static tabs never depend on it."""
    global _engine
    with _engine_lock:
        if _engine is None:
            from inference import InferenceEngine
            _engine = InferenceEngine(DATA)
        return _engine


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/data/"):
            target = (DATA / clean[len("/data/"):]).resolve()
            return str(target) if DATA in target.parents else str(DATA / "missing")
        return super().translate_path(path)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path.startswith("/api/"):
            return self.api(parts.path, dict(parse_qsl(parts.query)))
        return super().do_GET()

    def api(self, route: str, query: dict) -> None:
        try:
            if route == "/api/options":
                return self.reply(200, engine().options())
            if route == "/api/infer":
                return self.reply(200, engine().infer(query))
            return self.reply(404, {"error": f"no endpoint {route}"})
        except ImportError as exc:
            return self.reply(503, {"error": f"the controller needs the project virtualenv ({exc.name} is missing): "
                                             "run the server with .venv/bin/python"})
        except (ValueError, KeyError) as exc:   # InferenceError, GardenError subclasses, bad parameters
            return self.reply(400, {"error": str(exc).strip("'\"")})
        except Exception as exc:
            traceback.print_exc()
            return self.reply(500, {"error": f"{type(exc).__name__}: {exc}"})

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

    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass


def main() -> None:
    global DATA
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--data", type=Path, default=DATA, help="folder with meta.json, grid.bin, dem.bin and the series files")
    args = parser.parse_args()
    DATA = args.data.resolve()
    if not (DATA / "meta.json").exists():
        raise SystemExit(f"No data in {DATA}. Run: python ML/dashboard/build_dashboard_data.py")
    handler = lambda *a, **k: Handler(*a, directory=str(WEB), **k)  # noqa: E731
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    url = f"http://localhost:{args.port}/"
    print(f"Dashboard at {url}  (Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
