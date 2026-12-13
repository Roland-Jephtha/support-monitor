"""
Flask keep-alive server for the Render worker.

Gives the worker a public URL with two routes, GET / and GET /health, that
return JSON. UptimeRobot pings that URL every 5 minutes so Render's free Web
Service never goes to sleep.

It runs inside a daemon thread so the Flask server never blocks the Discord
gateway / asyncio event loop.

Usage (from worker.py):

    from keep_alive import keep_alive

    keep_alive(status_provider=my_status_fn, port=PORT)

`status_provider` is an optional zero-argument callable returning a JSON-able
dict (worker group, online/total counts, etc.). If omitted, a minimal
{"status": "ok"} payload is returned.
"""

import logging
import os
import threading

from flask import Flask, jsonify

log = logging.getLogger("keep_alive")

_app = Flask(__name__)
_status_provider = None


@_app.route("/")
@_app.route("/health")
def _health():
    if _status_provider is not None:
        try:
            return jsonify(_status_provider())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"status": "ok", "note": f"status error: {exc}"})
    return jsonify({"status": "ok"})


def _run(host, port):
    # use_reloader=False so Flask does not fork a second process/thread.
    _app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)


def keep_alive(status_provider=None, port=None, host="0.0.0.0"):
    """Start the Flask keep-alive server in a background daemon thread.

    Returns the Thread object. Safe to call once at worker startup.
    """
    global _status_provider
    _status_provider = status_provider
    if port is None:
        port = int(os.environ.get("PORT", "10000"))
    thread = threading.Thread(
        target=_run, args=(host, port), name="keep-alive", daemon=True
    )
    thread.start()
    log.info("Keep-alive (Flask) server listening on %s:%s", host, port)
    return thread
