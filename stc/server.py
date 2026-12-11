import argparse
import json
import mimetypes
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .corpus import Corpus, ROOT, build_demo
from .exports import campaign_zip
from .pipeline import Pipeline
from .store import Store


def make_server(port=8765, corpus=None, store=None):
    corpus = corpus or Corpus()
    store = store or Store(ROOT / "runtime" / "campaigns.sqlite3")
    token = secrets.token_urlsafe(32)
    pipeline = Pipeline(corpus)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def trusted(self):
            host = self.headers.get("Host", "")
            allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            origin = self.headers.get("Origin")
            return host in allowed and (not origin or origin in {"http://" + h for h in allowed}) and self.headers.get("Sec-Fetch-Site") != "cross-site"

        def respond(self, code, body, mime="application/json", attachment=None):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode() if mime == "application/json" else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", mime + ("; charset=utf-8" if mime.startswith("text/") or mime == "application/json" else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.trusted():
                return self.respond(403, {"error": "Untrusted request origin"})
            path = urlsplit(self.path).path
            query = parse_qs(urlsplit(self.path).query)
            try:
                studio = ROOT / "static" / "studio"
                if studio.is_dir() and (path == "/" or path in {"/design-system.css", "/login.css", "/landing.js"} or path.startswith(("/assets/", "/fonts/", "/brand/", "/images/"))):
                    target = (studio / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
                    if not target.is_relative_to(studio.resolve()) or not target.is_file():
                        return self.respond(404, {"error": "Asset not found"})
                    mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    if target.suffix == ".js":
                        mime = "text/javascript"
                    elif target.suffix == ".woff2":
                        mime = "font/woff2"
                    return self.respond(200, target.read_bytes(), mime)
                if path in ("/", "/app.js", "/style.css"):
                    file = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}[path]
                    mime = {"/": "text/html", "/app.js": "text/javascript", "/style.css": "text/css"}[path]
                    return self.respond(200, (ROOT / "static" / file).read_bytes(), mime)
                if path == "/api/bootstrap":
                    return self.respond(200, {"token": token, "products": corpus.products, "briefs": corpus.briefs,
                                               "provider": pipeline.provider.name, "campaigns": store.list()})
                if path == "/api/campaign":
                    return self.respond(200, store.get(query["id"][0]))
                if path == "/api/export":
                    return self.respond(200, campaign_zip(store.get(query["id"][0])), "application/zip", "campaign-export.zip")
                if path == "/api/asset":
                    campaign = store.get(query["id"][0])
                    asset = next(a for a in campaign["assets"] if a["asset_id"] == query["asset"][0])
                    return self.respond(200, asset["svg"].encode(), "image/svg+xml")
                if path == "/api/audit":
                    return self.respond(200, store.audit(query["id"][0]))
                if path == "/api/metrics":
                    return self.respond(200, store.metrics(query["id"][0]))
                return self.respond(404, {"error": "Not found"})
            except (KeyError, ValueError, StopIteration):
                return self.respond(400, {"error": "Invalid request or missing record"})

        def do_POST(self):
            if not self.trusted() or not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), token):
                return self.respond(403, {"error": "Reload the workbench before making changes"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1000000 or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    return self.respond(413, {"error": "Expected JSON under 1 MB"})
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Expected an object")
                path = urlsplit(self.path).path
                if path == "/api/generate":
                    return self.respond(201, store.add(pipeline.run(data["brief_id"], data.get("method", "P"), data.get("overrides"))))
                if path == "/api/transition":
                    return self.respond(200, store.mutate(data["id"], data["version"], data["action"], data.get("data")))
                if path == "/api/metrics":
                    return self.respond(200, store.import_metrics(data["id"], data["records"]))
                return self.respond(404, {"error": "Not found"})
            except (ValueError, KeyError, StopIteration, TypeError) as exc:
                return self.respond(400, {"error": str(exc) if isinstance(exc, ValueError) else "Invalid input fields"})
            except Exception:
                return self.respond(500, {"error": "Operation failed; no success has been recorded"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.store = store
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--init-demo", action="store_true")
    args = parser.parse_args()
    if args.init_demo or not (ROOT / "data" / "products.jsonl").exists():
        build_demo()
    server = make_server(args.port)
    stopping = threading.Event()

    def worker():
        while not stopping.wait(5):
            try:
                server.store.dispatch_due()
            except Exception as exc:
                print(f"Scheduler paused this cycle: {type(exc).__name__}")

    threading.Thread(target=worker, daemon=True).start()
    print(f"Signal-to-Campaign: http://127.0.0.1:{server.server_port} (local mock delivery)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        server.server_close()


if __name__ == "__main__":
    main()
