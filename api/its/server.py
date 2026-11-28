#!/usr/bin/env python3
"""ITS (Long Beach) service for the TMS: container watchlist and gate tracking.

Pure stdlib HTTP server plus requests and psycopg2, like api/apm/server.py. nginx serves it at
/its/. Everything it does is a JSON endpoint, so the ITS page is only one caller; the dispatch
sheet can ask the same questions.

  GET    /health                    service, mock/live mode, API usage and limits
  GET    /containers/{number}       one container (?refresh=1 asks ITS again)
  GET    /watchlist                 watched containers, recent events, settings
  POST   /watchlist                 {containers, note?, notifyEmail?}  start watching
  POST   /watchlist/{number}        {note?, notifyEmail?}              change one
  DELETE /watchlist/{number}        stop watching
  POST   /watchlist/check           ask ITS now
  POST   /watchlist/seen            {ids?}  dismiss events (all when no ids)
  POST   /watchlist/settings        {emailTo}
  GET    /gate                      gate moves and visits (?date=YYYY-MM-DD, default current shift)
  POST   /gate/check                {date?}  ask ITS now

Credentials and DATABASE_URL come from the environment (docker/.env), never from this file.
"""

import json
import traceback
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import client
import gate
import watchlist

PORT = 8041


def route(method, path, query, body):
    """Returns the JSON-ready answer, or None when nothing matches."""
    parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
    head = parts[0] if parts else ""
    arg = parts[1] if len(parts) > 1 else None
    if len(parts) > 2:
        return None

    if method == "GET":
        if head in ("health", "status") and arg is None:
            return {"ok": True, "service": "its", **client.status()}
        if head == "containers" and arg:
            return watchlist.container(arg, refresh=query.get("refresh") in ("1", "true"))
        if head == "watchlist" and arg is None:
            return watchlist.list_all()
        if head == "gate" and arg is None:
            return gate.day(query.get("date"))
    elif method == "POST":
        if head == "watchlist":
            if arg is None:
                return watchlist.add(body)
            if arg == "check":
                return watchlist.check_now(body)
            if arg == "seen":
                return watchlist.mark_seen(body)
            if arg == "settings":
                return watchlist.save_settings(body)
            return watchlist.update(arg, body)
        if head == "gate" and arg == "check":
            return gate.check_now(body)
    elif method == "DELETE":
        if head == "watchlist" and arg:
            return watchlist.remove(arg)
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if "/health" not in str(args[0]):
            print(f"[{self.log_date_time_string()}] {args[0]}", flush=True)

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self, method):
        url = urllib.parse.urlparse(self.path)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        body = {}
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                return self.send_json({"error": "Invalid JSON"}, 400)
            if not isinstance(body, dict):
                return self.send_json({"error": "The request body must be a JSON object"}, 400)
        try:
            result = route(method, url.path, query, body)
            if result is None:
                return self.send_json({"error": f"Unknown endpoint: {method} {url.path}"}, 404)
            self.send_json(result)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)
        except client.ItsNotConfigured as e:
            self.send_json({"error": str(e), "code": "not_configured"}, 503)
        except client.ItsRateLimited as e:
            self.send_json({"error": str(e), "code": "rate_limited"}, 429)
        except client.ItsError as e:
            self.send_json({"error": str(e), "code": "its_error"}, 502)
        except Exception as e:
            print(f"[error] {method} {url.path}: " + traceback.format_exc(), flush=True)
            self.send_json({"error": str(e)}, 500)

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_DELETE(self):
        self.handle_request("DELETE")


if __name__ == "__main__":
    mode = "MOCK responses, nothing is sent to ITS" if client.MOCK else f"LIVE against {client.BASE_URL}"
    print(f"=== ITS service on :{PORT} ({mode}) ===", flush=True)
    if not client.configured():
        print("[its] ITS_USERNAME / ITS_PASSWORD are not set; calls to ITS will be refused", flush=True)
    watchlist.start()
    gate.start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
