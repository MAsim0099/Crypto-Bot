"""Flask dashboard for the futures bot.

The dashboard is deliberately read-mostly.  It never talks to MEXC and never
holds API keys: it reads the engine's published state file and the SQLite
database, and it writes only two small files -

* ``control.json``  - pause / stop / kill switch / flatten request;
* ``overrides.json`` - whitelisted risk settings the engine applies next loop.

Run it beside the engine (``python run_futures.py dashboard``); bind to
127.0.0.1 by default and set ``DASHBOARD_PASSWORD`` if it must listen wider.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any

from flask import (
    Flask, Response, jsonify, redirect, render_template, request, session, url_for,
)

from .config import Config, OVERRIDE_KEYS, load_config, save_overrides
from .control import ControlStore
from .database import Database
from .models import ControlState
from .util import read_json, utc_stamp

log = logging.getLogger("futures.dashboard")

STATE_FILE = "live_state.json"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Dashboard:
    def __init__(self, config: Config):
        self.cfg = config
        self.state_dir = Path(config.get("engine.state_dir", "futures_state"))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / STATE_FILE
        self.control = ControlStore(
            config.get("engine.control_path", str(self.state_dir / "control.json")),
            str(config.get("mode", "live")),
        )
        self.db_path = config.get("engine.db_path", str(self.state_dir / "futures.db"))
        self.password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
        self.app = Flask(__name__, template_folder="templates", static_folder="static")
        self.app.secret_key = os.environ.get("DASHBOARD_SECRET", "").strip() or os.urandom(24)
        self.app.config["JSON_SORT_KEYS"] = False
        self._register()

    # ------------------------------------------------------------- helpers
    def _db(self) -> Database | None:
        try:
            return Database(self.db_path)
        except Exception as exc:  # database may not exist before the first run
            log.debug("db unavailable: %s", exc)
            return None

    def _state(self) -> dict[str, Any]:
        state = read_json(self.state_path, {}) or {}
        state.setdefault("mode", self.cfg.get("mode", "live"))
        return state

    def _authorised(self) -> bool:
        if not self.password:
            return True
        return bool(session.get("auth"))

    # -------------------------------------------------------------- routes
    def _register(self) -> None:
        app = self.app

        @app.before_request
        def _guard():
            if request.path.startswith("/static"):
                return None
            if not self.password:
                return None
            if request.path in {"/login"}:
                return None
            if not session.get("auth"):
                return redirect(url_for("login"))
            return None

        @app.route("/login", methods=["GET", "POST"])
        def login():
            error = ""
            if request.method == "POST":
                supplied = request.form.get("password", "")
                if self.password and hmac.compare_digest(supplied, self.password):
                    session["auth"] = True
                    return redirect(url_for("index"))
                error = "invalid password"
            return render_template("login.html", error=error)

        @app.route("/logout")
        def logout():
            session.clear()
            return redirect(url_for("login"))

        @app.route("/")
        def index():
            state = self._state()
            db = self._db()
            trades, decisions, events, scans = [], [], [], []
            if db is not None:
                try:
                    trades = db.recent_trades(30)
                    decisions = db.recent_decisions(20)
                    events = db.recent_events(40)
                    scans = db.latest_scans(24)
                finally:
                    db.close()
            control = self.control.load()
            return render_template(
                "index.html", state=state, control=control,
                trades=trades, decisions=decisions, events=events, scans=scans,
                stamp=utc_stamp(),
            )

        @app.route("/trades")
        def trades_page():
            db = self._db()
            rows, stats, by_strategy = [], {}, []
            if db is not None:
                try:
                    rows = db.recent_trades(200)
                    stats = db.trade_stats()
                    by_strategy = db.strategy_stats()
                finally:
                    db.close()
            return render_template(
                "trades.html", trades=rows, stats=stats,
                by_strategy=by_strategy, state=self._state(),
            )

        @app.route("/news")
        def news_page():
            state = self._state()
            return render_template("news.html", state=state, news=state.get("news") or {})

        @app.route("/settings")
        def settings_page():
            state = self._state()
            return render_template(
                "settings.html", state=state,
                risk=self.cfg.get("risk", {}),
                strategy=self.cfg.get("strategy", {}),
                overrides=read_json(self.state_dir / "overrides.json", {}) or {},
                keys=sorted(OVERRIDE_KEYS),
            )

        # ------------------------------------------------------------- api
        @app.get("/api/state")
        def api_state():
            return jsonify(self._state())

        @app.get("/api/control")
        def api_control():
            return jsonify(self.control.load().to_dict())

        @app.post("/api/control")
        def api_control_set():
            payload = request.get_json(silent=True) or request.form.to_dict()
            action = str(payload.get("action", "")).lower()
            reason = str(payload.get("reason", "dashboard"))[:200]
            if action == "pause":
                state = self.control.pause(reason)
            elif action == "resume":
                state = self.control.resume(reason)
            elif action == "stop":
                state = self.control.stop(reason)
            elif action == "kill":
                state = self.control.kill(reason or "emergency shutdown")
            elif action in {"clear_kill", "clear"}:
                state = self.control.clear_kill()
            elif action == "flatten":
                state = self.control.update(flatten_requested=True, reason=reason)
            elif action == "start":
                state = self.control.update(
                    running=True, paused=False, kill_switch=False,
                    flatten_requested=False, reason=reason,
                )
            else:
                return jsonify({"ok": False, "error": f"unknown action {action}"}), 400
            return jsonify({"ok": True, "control": state.to_dict()})

        @app.post("/api/risk")
        def api_risk():
            payload = request.get_json(silent=True) or request.form.to_dict()
            values = {k: v for k, v in payload.items() if k in OVERRIDE_KEYS}
            changed = save_overrides(self.cfg, values)
            return jsonify({"ok": True, "changed": changed})

        @app.get("/api/trades")
        def api_trades():
            db = self._db()
            if db is None:
                return jsonify({"trades": [], "stats": {}})
            try:
                return jsonify({
                    "trades": db.recent_trades(int(request.args.get("limit", 100))),
                    "stats": db.trade_stats(),
                    "by_strategy": db.strategy_stats(),
                })
            finally:
                db.close()

        @app.get("/api/decisions")
        def api_decisions():
            db = self._db()
            if db is None:
                return jsonify([])
            try:
                return jsonify(db.recent_decisions(int(request.args.get("limit", 50))))
            finally:
                db.close()

        @app.get("/api/events")
        def api_events():
            db = self._db()
            if db is None:
                return jsonify([])
            try:
                return jsonify(db.recent_events(int(request.args.get("limit", 100))))
            finally:
                db.close()

        @app.get("/api/scans")
        def api_scans():
            db = self._db()
            if db is None:
                return jsonify([])
            try:
                return jsonify(db.latest_scans(int(request.args.get("limit", 40))))
            finally:
                db.close()

        @app.get("/healthz")
        def healthz():
            state = self._state()
            age = 0
            try:
                import time as _time
                age = int(_time.time() - int(state.get("ts", 0)) / 1000)
            except (TypeError, ValueError):
                age = 0
            return jsonify({
                "ok": True,
                "engine_state_age_seconds": age,
                "mode": state.get("mode", "unknown"),
                "control": self.control.load().to_dict(),
            })

        @app.after_request
        def _headers(response: Response):
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Cache-Control"] = "no-store"
            return response

    # ---------------------------------------------------------------- run
    def run(self, host: str | None = None, port: int | None = None, debug: bool | None = None) -> None:
        host = host or str(self.cfg.get("dashboard.host", "127.0.0.1"))
        port = int(port or self.cfg.get("dashboard.port", 8080))
        debug = bool(self.cfg.get("dashboard.debug", False)) if debug is None else debug
        if host not in {"127.0.0.1", "localhost"} and not self.password:
            log.warning(
                "dashboard is binding to %s without DASHBOARD_PASSWORD - refusing",
                host,
            )
            host = "127.0.0.1"
        log.info("dashboard http://%s:%d", host, port)
        self.app.run(host=host, port=port, debug=debug, use_reloader=False, threaded=True)


def create_app(config: Config | None = None) -> Flask:
    cfg = config or load_config()
    return Dashboard(cfg).app


__all__ = ["Dashboard", "create_app"]
