"""Authenticated single-owner deployment behind Netlify and Render HTTPS."""
import hmac
import os
import secrets
import threading
from datetime import timedelta

from flask import Flask, Response, jsonify, redirect, request, session
from werkzeug.exceptions import HTTPException

from .corpus import Corpus, ROOT
from .exports import campaign_zip
from .pipeline import Pipeline
from .store import Store


def create_app(config=None, corpus=None, store=None):
    app = Flask(__name__, static_folder=None)
    app.config.update(
        SECRET_KEY=os.environ.get("STC_SECRET_KEY"),
        STC_PASSWORD=os.environ.get("STC_PASSWORD"),
        STC_ORIGINS=os.environ.get("STC_ORIGINS", "").split(","),
        SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=1_000_000,
    )
    app.config.update(config or {})
    if not app.config["SECRET_KEY"] or not app.config["STC_PASSWORD"]:
        raise ValueError("STC_SECRET_KEY and STC_PASSWORD are required")
    corpus = corpus or Corpus()
    store = store or Store(os.environ.get("STC_DATABASE", str(ROOT / "runtime" / "campaigns.sqlite3")))
    pipeline = Pipeline(corpus)
    app.extensions["campaign_store"] = store

    @app.before_request
    def protect():
        if request.path == "/healthz" and request.method == "GET":
            return None
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="Untrusted request origin"), 403
        origin = request.headers.get("Origin")
        if origin and origin not in app.config["STC_ORIGINS"]:
            return jsonify(error="Untrusted request origin"), 403
        if request.path == "/login":
            return None
        if not session.get("authenticated"):
            return jsonify(error="Sign in to open your campaign studio"), 401
        if request.method == "POST":
            if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), session.get("csrf", "missing")):
                return jsonify(error="Reload the studio before making changes"), 403
            if not request.is_json:
                return jsonify(error="Expected JSON"), 415

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.errorhandler(Exception)
    def error(exc):
        if isinstance(exc, HTTPException):
            return jsonify(error=exc.description), exc.code
        if isinstance(exc, (ValueError, KeyError, TypeError, StopIteration)):
            return jsonify(error=str(exc) if isinstance(exc, ValueError) else "Invalid input fields"), 400
        app.logger.exception("Campaign operation failed")
        return jsonify(error="Operation failed; no success has been recorded"), 500

    @app.get("/healthz")
    def health():
        return jsonify(status="ok")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if not hmac.compare_digest(request.form.get("csrf", ""), session.get("login_csrf", "missing")):
                return "Reload the sign-in page.", 403
            if not hmac.compare_digest(request.form.get("password", "").encode(), app.config["STC_PASSWORD"].encode()):
                return "Incorrect password. Return to /login to try again.", 401
            session.clear()
            session.update(authenticated=True, csrf=secrets.token_urlsafe(32))
            session.permanent = True
            return redirect("/")
        session["login_csrf"] = secrets.token_urlsafe(32)
        return Response('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in | Campaign Studio</title><link rel="stylesheet" href="/login.css"><body><main><h1>Campaign Studio</h1><p>Enter your studio password to access your campaigns.</p><form method="post"><input type="hidden" name="csrf" value="' + session["login_csrf"] + '"><label>Studio password <input type="password" name="password" required autocomplete="current-password"></label><button>Sign in</button></form></main></body></html>', mimetype="text/html")

    @app.get("/api/bootstrap")
    def bootstrap():
        return jsonify(token=session["csrf"], products=corpus.products, briefs=corpus.briefs,
                       provider=pipeline.provider.name, campaigns=store.list())

    @app.get("/api/campaign")
    def campaign():
        return jsonify(store.get(request.args["id"]))

    @app.get("/api/export")
    def export():
        return Response(campaign_zip(store.get(request.args["id"])), mimetype="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="campaign-export.zip"'})

    @app.get("/api/asset")
    def asset():
        item = next(a for a in store.get(request.args["id"])["assets"] if a["asset_id"] == request.args["asset"])
        return Response(item["svg"], mimetype="image/svg+xml")

    @app.get("/api/audit")
    def audit():
        return jsonify(store.audit(request.args["id"]))

    @app.route("/api/metrics", methods=["GET", "POST"])
    def metrics():
        if request.method == "GET":
            return jsonify(store.metrics(request.args["id"]))
        data = request.get_json()
        return jsonify(store.import_metrics(data["id"], data["records"]))

    @app.post("/api/generate")
    def generate():
        data = request.get_json()
        return jsonify(store.add(pipeline.run(data["brief_id"], data.get("method", "P"), data.get("overrides")))), 201

    @app.post("/api/transition")
    def transition():
        data = request.get_json()
        return jsonify(store.mutate(data["id"], data["version"], data["action"], data.get("data")))

    return app


def main():
    from waitress import serve
    app = create_app()
    stopping = threading.Event()

    def dispatch():
        while not stopping.wait(5):
            try:
                app.extensions["campaign_store"].dispatch_due()
            except Exception:
                app.logger.exception("Mock scheduler cycle failed")

    threading.Thread(target=dispatch, daemon=True).start()
    try:
        serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")), threads=4)
    finally:
        stopping.set()


if __name__ == "__main__":
    main()
