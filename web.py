#!/usr/bin/env python3
"""
Lunos web control - brighter/darker from any computer on the network.

When Lunos runs on a separate machine (a Raspberry Pi on a spare monitor input),
the computers in front of the monitor have no control socket to talk to. This is
a small page plus three POST endpoints that a keyboard shortcut can call with
curl, so nothing has to be installed on them:

    curl -X POST http://lunos-pi.local:8090/brighter

Off by default: there is no login, so everyone on the network who can reach the
port can use it. That is why it offers only steps and "automatic", and never the
config or restart commands of the control socket.

Stdlib only, and like control.py it deliberately imports nothing from `main`.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import urlsplit

STEP_PCT = 5
REQUEST_TIMEOUT_SECONDS = 10  # a client that connects and says nothing must not hold a thread forever

ACTIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "/brighter": ("adjust_brightness", {"step_pct": STEP_PCT}),
    "/darker": ("adjust_brightness", {"step_pct": -STEP_PCT}),
    "/auto": ("set_offset", {"offset_pct": 0}),
}

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lunos</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 1.1rem system-ui, sans-serif; max-width: 22rem; margin: 12vh auto; padding: 0 1rem; text-align: center; }
  #brightness { font-size: 4rem; font-variant-numeric: tabular-nums; }
  #status { min-height: 3em; opacity: .75; }
  .steps { display: flex; gap: .75rem; margin: 1rem 0 .75rem; }
  button { font: inherit; padding: 1rem; width: 100%; cursor: pointer; }
</style>
</head>
<body>
<div id="brightness">&ndash;</div>
<p id="status" role="status">Connecting&hellip;</p>
<div class="steps">
  <button data-action="/darker">Darker</button>
  <button data-action="/brighter">Brighter</button>
</div>
<button data-action="/auto">Automatic</button>
<script>
  const brightness = document.getElementById("brightness");
  const status = document.getElementById("status");

  function show(state) {
    if (state.brightness_pct === undefined) return;
    brightness.textContent = state.brightness_pct + "%";
    if (!state.sensor_connected) {
      status.textContent = "No light sensor. Changes apply once it is back.";
    } else if (state.last_error) {
      status.textContent = state.last_error;
    } else if (state.paused) {
      status.textContent = "Automatic adjustment is paused.";
    } else {
      const offset = state.offset_pct;
      status.textContent = offset ? "Automatic " + (offset > 0 ? "+" : "") + offset + "%" : "Automatic";
    }
  }

  async function request(path, options) {
    try {
      const response = await fetch(path, options);
      if (!response.ok) throw new Error(response.status);
      return await response.json();
    } catch (error) {
      status.textContent = "Lunos is not answering.";
      return null;
    }
  }

  async function refresh() {
    const reply = await request("/state");
    if (reply) show(reply.state);
  }

  async function act(action) {
    const reply = await request(action, { method: "POST" });
    if (reply) status.textContent = "Applying\\u2026";
  }

  for (const button of document.querySelectorAll("button")) {
    button.addEventListener("click", () => act(button.dataset.action));
  }
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 1500);
</script>
</body>
</html>
"""


def log(message: str) -> None:
    # Deliberately not imported from main - see the module docstring.
    print(message, flush=True)


class WebTarget(Protocol):
    def dispatch(self, name: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    def snapshot(self) -> dict[str, Any]: ...


class _Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
        elif self.path == "/state":
            self._send_json(200, {"ok": True, "state": self.server.app.snapshot()})  # type: ignore[attr-defined]
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        action = ACTIONS.get(self.path)
        if action is None:
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        # Browsers send Origin with every cross-site POST, curl sends none. Without this
        # check any website open on the network could change the brightness.
        origin = self.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc != self.headers.get("Host"):
            self._send_json(403, {"ok": False, "error": "cross-site request refused"})
            return
        name, payload = action
        reply = self.server.app.dispatch(name, dict(payload))  # type: ignore[attr-defined]
        self._send_json(200 if reply.get("ok") else 400, reply)

    def _send_json(self, status: int, reply: dict[str, Any]) -> None:
        self._send(status, "application/json", (json.dumps(reply) + "\n").encode("utf-8"))

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the page polls; one journal line per request would bury the lux log


class WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: WebTarget):
        self.app = app
        super().__init__(address, _Handler)


def serve(app: WebTarget, port: int, poll_interval: float = 0.5) -> WebServer | None:
    """Starts the web control in a background thread. Returns None (and logs) when the
    port cannot be opened: brightness control must not depend on it."""
    try:
        server = WebServer(("", port), app)
    except OSError as error:
        log(f"Web control unavailable on port {port} ({error}); continuing without it")
        return None
    threading.Thread(
        target=server.serve_forever, args=(poll_interval,), name="lunos-web", daemon=True
    ).start()
    log(f"Web control listening on port {server.server_address[1]}")
    return server
