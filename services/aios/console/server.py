"""The console's HTTP service: standard library only, local only, the portal's static files, read-only data API,
guarded demo routes, and in demo mode the operator console page.

Every request passes, in this order: the peer address must be a loopback address and the ``Host`` header must be
``127.0.0.1`` or ``localhost`` (else 403, no data); then the route. Data API paths (``/api/...``) answer GET and
HEAD only (any other method: 405). The demo routes (``/demo/...``) exist only in demo mode (in normal mode: 404);
they need the demo token in the ``X-Demo-Token`` header (none: 401, wrong: 403; a token in the URL is never read)
and then hand over to the handler registered for the route (none registered: 501). All are POST but
``GET /demo/state``. The registration points: the approval decision (XAIOS-325, ``demo_actions.py``), new case and
state (XAIOS-317, ``demo_session.py``) and reset (XAIOS-346, ``demo_session.py`` and ``demo_round.py``), all registered
at start-up. While a reset changes the data, the data API and the other demo routes answer 503. The operator console
page (``/console``) and its files exist only in demo mode (in normal mode: 404). A handler refuses a request with
:class:`DemoError`. Demo mode does not start on a data directory inside the repository's ``var/``; on start it makes a
new round when there is no data directory yet or the demo created it (``demo_round.py``).

Nothing the service sends contains the demo token, a credential-looking environment value or a full bank account
(see ``redact.py``). Nothing is logged.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

import yaml

from aios.adapters.erp.mock import db as erp_db
from aios.common import clock
from aios.common.config import load_for_service
from aios.common.context import DATA_ROOT_NAME, REPO_ROOT, get_context
from aios.console import demo_round, guards, redact
from aios.console.api import Api, NotFound
from aios.console.sources import ReadOnlyRules, ReadOnlyTracker, SourceUnavailable

__all__ = ["ConsoleService", "ConsoleStartError", "DemoError", "DemoRequest"]

MODES = ("normal", "demo")
TOKEN_HEADER = "X-Demo-Token"
CONSOLE_CONFIG = Path("config") / "runtime" / "console.yaml"
CSP = "default-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
# The portal pages carry inline ``style=`` attributes (the prototype's); styles cannot run code, so only here the
# style source allows them. ``script-src`` stays 'self' everywhere: no inline script, no inline event handler.
PORTAL_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
PORTAL_DIR = Path(__file__).resolve().parent / "portal"
# The only files the console serves as static content (exact names, no directory listing, no other path).
PORTAL_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "bind.js": "text/javascript; charset=utf-8",
    "demo-session.js": "text/javascript; charset=utf-8",  # shared by the product page and the operator console
    "styles.css": "text/css; charset=utf-8",
    "i18n/en.js": "text/javascript; charset=utf-8",
    "today.js": "text/javascript; charset=utf-8",  # not a file: ConsoleService.today_script
}
# The operator console's files, from the same folder: served in demo mode only.
CONSOLE_FILES = {
    "console.html": "text/html; charset=utf-8",
    "console.js": "text/javascript; charset=utf-8",
    "console.css": "text/css; charset=utf-8",
}
CONSOLE_PAGE = "/console"
MAX_BODY_BYTES = 64 * 1024
_DEMO_ROUTES = (
    (re.compile(r"^/demo/approvals/([A-Za-z0-9_.-]{1,128})/decision$"), "approval_decision"),
    (re.compile(r"^/demo/cases$"), "create_case"),
    (re.compile(r"^/demo/reset$"), "reset"),
    (re.compile(r"^/demo/state$"), "state"),
)
_GET_ROUTES = frozenset({"state"})  # every other demo route is POST
_NEEDS_ROUND = frozenset({"approval_decision", "create_case"})  # refused while the round is incomplete
_RESETTING = {"error": "resetting", "reason": "重來中"}
_UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT")


class ConsoleStartError(Exception):
    """The service must not start (fail closed)."""


class DemoError(Exception):
    """A demo handler refuses the request: the HTTP status, the reason and further fields sent back."""

    def __init__(self, status: int, reason: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.extra = extra or {}


@dataclass(frozen=True)
class DemoRequest:
    """What a registered demo handler gets after the guards passed."""

    route: str  # approval_decision | create_case | reset | state
    params: dict[str, str]  # approval_decision: {"item_id": ...}
    body: Any  # the parsed JSON body, or None


DemoHandler = Callable[[DemoRequest], dict[str, Any]]


class ConsoleService:
    """One console instance for the context's tenant.

    ``mode`` is ``normal`` or ``demo``; ``port`` 0 picks a free port (default: ``console.yaml`` ``server.port``);
    ``host`` must be a loopback address. In normal mode the service refuses to start when this process can write
    to its data directory or ``config/`` (spec section 6); ``readonly_selfcheck=False`` skips that check, for
    tests whose temporary directories are writable. ``peer_of`` returns the peer address of a request (default:
    the socket's); tests inject another address there.
    """

    def __init__(
        self,
        mode: str = "normal",
        host: str = "127.0.0.1",
        port: int | None = None,
        *,
        readonly_selfcheck: bool = True,
        peer_of: Callable[[BaseHTTPRequestHandler], str] | None = None,
    ) -> None:
        if mode not in MODES:
            raise ConsoleStartError(f"mode must be one of {MODES}, got {mode!r}")
        if not guards.is_loopback(host):
            raise ConsoleStartError(f"the console listens on a loopback address only, not {host!r}")
        self.mode = mode
        self.context = get_context()
        # Before anything is opened or written: demo mode writes, and never into the repository's runtime data.
        if mode == "demo" and self.context.data_dir.resolve().is_relative_to((REPO_ROOT / DATA_ROOT_NAME).resolve()):
            raise ConsoleStartError(
                f"demo mode needs its own data directory, not one inside {REPO_ROOT / DATA_ROOT_NAME}; "
                "set AIOS_DATA_DIR"
            )
        self.config = load_for_service()
        self.console_cfg = yaml.safe_load((REPO_ROOT / CONSOLE_CONFIG).read_text(encoding="utf-8"))
        if mode == "normal" and readonly_selfcheck:
            self._check_read_only()
        self._token = guards.new_token() if mode == "demo" else None
        self._peer_of = peer_of or (lambda handler: handler.client_address[0])
        self._handlers: dict[str, DemoHandler] = {}
        self._demo_session = None
        self.gate = demo_round.RequestGate()  # shut only by a reset (demo mode)
        self.rounds = None
        if mode == "demo":
            from aios.console import (  # both import this module
                demo_actions,
                demo_session,
            )

            self.rounds = demo_round.DemoRounds(
                self.context.data_dir, self.context.tenant, self.gate, self.round_started
            )
            self.register_demo_handler("approval_decision", demo_actions.approval_decision_handler(self))
            self._demo_session = demo_session.DemoSession(self)
            self.register_demo_handler("create_case", self._demo_session.create_case)
            self.register_demo_handler("state", self._demo_session.state)
            self.register_demo_handler("reset", self._demo_session.reset)
            self.register_round_component(self._demo_session)
        self.started_at = clock.now()
        tracker = ReadOnlyTracker()
        rules = ReadOnlyRules(
            tracker, roster=self.config.roster, processes=self.config.processes,
            business_rules=self.config.tenant["business_rules"],
        )
        self.api = Api(self.config, tracker, rules, self.console_cfg, self.started_at, self.redactor)
        listen = (self.console_cfg.get("server") or {}).get("port", 8787) if port is None else port
        self.httpd = _ConsoleServer((host, listen), _make_handler(self))
        self._thread: threading.Thread | None = None
        # After the port is taken: a second start on the same port must not move a running demo's data.
        if self.rounds is not None:
            try:
                if self.rounds.start():
                    self.round_started()
            except demo_round.RoundError as exc:
                self.httpd.server_close()
                raise ConsoleStartError(exc.reason) from exc

    # --- life cycle ----------------------------------------------------------------------------------
    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    @property
    def host(self) -> str:
        return str(self.httpd.server_address[0])

    @property
    def demo_token(self) -> str | None:
        """The token of this start (demo mode only); the launcher hands it to the two windows."""
        return self._token

    @property
    def demo_session(self) -> Any:
        """The ``demo_session.DemoSession`` of a demo console (the launcher starts and stops its dispatcher)."""
        return self._demo_session

    def register_demo_handler(self, route: str, handler: DemoHandler) -> None:
        """Connect the behaviour of a demo route: ``approval_decision``, ``create_case``, ``reset`` or ``state``."""
        if self.mode != "demo":
            raise ConsoleStartError("demo handlers exist in demo mode only")
        if route not in {name for _, name in _DEMO_ROUTES}:
            raise ConsoleStartError(f"unknown demo route {route!r}")
        self._handlers[route] = handler

    def demo_handler(self, route: str) -> DemoHandler | None:
        return self._handlers.get(route)

    def register_round_component(self, component: demo_round.RoundComponent) -> None:
        """The hook for stopping and restarting further components at a reset (XAIOS-345: the dispatcher)."""
        if self.rounds is None:
            raise ConsoleStartError("round components exist in demo mode only")
        self.rounds.components.append(component)

    def round_started(self) -> None:
        """New data is in place: the numbers "since start" and the base day of the dates begin again."""
        self.started_at = self.api.started_at = clock.now()

    def start(self) -> ConsoleService:
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="console", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._thread is not None:
            self.httpd.shutdown()
            self._thread.join(timeout=10)
        self.httpd.server_close()
        if self.rounds is not None:
            self.rounds.wait(self.rounds.stop_timeout)
        if self._demo_session is not None:  # after the server: no new case can be asked for
            self._demo_session.close()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- start-up self check (spec section 6) -------------------------------------------------------
    def _check_read_only(self) -> None:
        for directory in (self.context.data_dir, REPO_ROOT / "config"):
            if not directory.is_dir():
                continue
            probe = directory / f".console-write-probe-{secrets.token_hex(4)}"
            try:
                os.close(os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except OSError:
                continue  # cannot write here: as required
            probe.unlink(missing_ok=True)
            raise ConsoleStartError(
                f"this process can write to {directory}; the normal-mode console needs read-only access there"
            )

    # --- response bodies -----------------------------------------------------------------------------
    def today_script(self) -> bytes:
        """``/portal/today.js``: the base day of the portal's dates, the local date of this start."""
        return f"const BASE_DAY='{self.started_at.astimezone().date().isoformat()}';\n".encode()

    def redactor(self, accounts: bool = True) -> redact.Redactor:
        """``accounts=False`` opens no database: for the fixed texts answered outside the request gate."""
        found: set[str] = set()
        noted: set[str] = set()
        if accounts:
            # One by one: when the ERP cannot be read, the accounts of the seed are still masked.
            for known, load in ((found, lambda: redact.known_accounts(None, erp_db.seed_path())),
                                (found, lambda: redact.known_accounts(erp_db.database_path(), None)),
                                (noted, lambda: redact.invoice_accounts(erp_db.database_path())),
                                (noted, lambda: redact.note_accounts(erp_db.database_path()))):  # fmt: skip
                try:
                    known |= load()
                except Exception as exc:  # noqa: BLE001 - an unreadable ERP must not stop the other sources
                    print(f"console: accounts not loaded ({type(exc).__name__})", file=sys.stderr, flush=True)
        return redact.Redactor(found, redact.secret_values([self._token] if self._token else []), noted)


class _ConsoleServer(ThreadingHTTPServer):
    """The port belongs to one process.

    On Windows the address reuse of ``HTTPServer`` lets a second process bind a port that is in use (a double click on
    the start shortcut would then move the data of the running demo), so the socket is made exclusive there. Elsewhere
    the reuse stays: it only lets a restart take the port of the process that just ended.
    """

    daemon_threads = True
    request_queue_size = 128  # the default of 5 is too short for two screens: Windows refuses the connections beyond it

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # exists on Windows only
        if exclusive is not None:
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A window that was closed while its request was answered is normal: no traceback on the launcher's screen."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def _make_handler(service: ConsoleService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"
        gated = False  # set while the request is let in by the gate (one request per instance: HTTP/1.0)

        # --- plumbing ---
        def log_message(self, format: str, *args: Any) -> None:  # nothing is logged (no tokens in URLs)
            return None

        def _send(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            # Data of the round is only answered inside the gate; the answers outside it are fixed texts, and reading
            # the accounts for them would open an ERP database that a reset may be moving or building.
            redactor = service.redactor() if self.gated else service.redactor(accounts=False)
            body = redactor.dump(payload)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _dispatch(self) -> None:
            method = self.command
            if not guards.is_loopback(service._peer_of(self)) or not guards.host_allowed(self.headers.get("Host")):
                self._send(403, {"error": "forbidden"})
                return
            path = urlsplit(self.path)
            console_page = path.path == CONSOLE_PAGE and service.mode == "demo"
            if path.path == "/" or path.path.startswith("/portal/") or console_page:
                self._static(method, path.path)
            elif path.path == "/demo" or path.path.startswith("/demo/"):
                self._demo(method, path.path)
            elif service.api.is_data_path(path.path):
                self._data(method, path.path, path.query)
            else:
                self._send(404, {"error": "not_found"})

        # --- the portal (static files) ---
        def _static(self, method: str, path: str) -> None:
            if method not in ("GET", "HEAD"):
                self._send(405, {"error": "method_not_allowed"}, {"Allow": "GET, HEAD"})
                return
            pages = {"/": "index.html", CONSOLE_PAGE: "console.html"}
            name = pages[path] if path in pages else path[len("/portal/"):]
            files = {**PORTAL_FILES, **CONSOLE_FILES} if service.mode == "demo" else PORTAL_FILES
            content_type = files.get(name)
            if content_type is None or ".." in path or "%" in path or "\\" in path:
                self._send(404, {"error": "not_found"})
                return
            try:
                body = service.today_script() if name == "today.js" else (PORTAL_DIR / name).read_bytes()
            except OSError:
                self._send(404, {"error": "not_found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", PORTAL_CSP)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        # --- data API ---
        def _data(self, method: str, path: str, query: str) -> None:
            if method not in ("GET", "HEAD"):
                self._send(405, {"error": "method_not_allowed"}, {"Allow": "GET, HEAD"})
                return
            with service.gate.request() as entered:
                if not entered:
                    self._send(503, _RESETTING)
                    return
                self.gated = True
                try:
                    payload = service.api.get(path, query)
                except NotFound:
                    self._send(404, {"error": "not_found"})
                except SourceUnavailable as exc:
                    self._send(503, {"error": "source_unavailable", "source": exc.source})
                except Exception as exc:  # noqa: BLE001 - the detail stays on the machine's stderr, class only
                    print(f"console: {type(exc).__name__} on a data request", file=sys.stderr, flush=True)
                    self._send(500, {"error": "internal"})
                else:
                    self._send(200, payload)

        # --- demo routes ---
        def _demo(self, method: str, path: str) -> None:
            if service.mode != "demo":
                self._send(404, {"error": "not_found"})
                return
            given = self.headers.get(TOKEN_HEADER)
            if not given:
                self._send(401, {"error": "token_required"})
                return
            if not guards.token_matches(service.demo_token or "", given):
                self._send(403, {"error": "token_invalid"})
                return
            for pattern, route in _DEMO_ROUTES:
                found = pattern.match(path)
                if found is None:
                    continue
                allowed = "GET" if route in _GET_ROUTES else "POST"
                if method != allowed:
                    self._send(405, {"error": "method_not_allowed"}, {"Allow": allowed})
                    return
                handler = service.demo_handler(route)
                if handler is None:
                    self._send(501, {"error": "not_implemented"})
                    return
                request = DemoRequest(route, {"item_id": found.group(1)} if found.groups() else {}, self._body())
                if route == "reset":  # it shuts the gate itself; a second one is refused by the round's lock
                    self._run_handler(handler, request)
                    return
                with service.gate.request() as entered:
                    self.gated = entered
                    if not entered:
                        self._send(503, _RESETTING)
                    elif route in _NEEDS_ROUND and service.rounds is not None and service.rounds.problem:
                        self._send(409, {"error": "refused", "reason": service.rounds.problem})
                    else:
                        self._run_handler(handler, request)
                return
            self._send(404, {"error": "not_found"})

        def _body(self) -> Any:
            try:
                length = min(int(self.headers.get("Content-Length") or 0), MAX_BODY_BYTES)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                return json.loads(raw.decode("utf-8")) if raw.strip() else None
            except (ValueError, RecursionError):  # not JSON, or nested too deeply to read
                return None

        def _run_handler(self, handler: DemoHandler, request: DemoRequest) -> None:
            try:
                result = handler(request)
            except DemoError as exc:
                self._send(exc.status, {**exc.extra, "error": "refused", "reason": exc.reason})
            except Exception as exc:  # noqa: BLE001 - class only, as for the data API
                print(f"console: {type(exc).__name__} in demo route {request.route}", file=sys.stderr, flush=True)
                self._send(500, {"error": "internal"})
            else:
                self._send(200, result)

    for name in ("GET", "HEAD", *_UNSAFE_METHODS):
        setattr(Handler, f"do_{name}", Handler._dispatch)
    return Handler
