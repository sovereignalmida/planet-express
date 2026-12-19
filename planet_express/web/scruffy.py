"""Scruffy's dashboard: Airlock authentication, read-only snapshots, and core RPC."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import signal
import sys
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import BadData, URLSafeSerializer

from planet_express import __version__
from planet_express.application import web_auth
from planet_express.application.mission_service import (
    MISSION_ID_RE,
    TERMINAL_STATUSES,
)
from planet_express.application.multi_host import Fleet
from planet_express.application.record import (
    NATURES as RECORD_NATURES,
    ORIGINS as RECORD_ORIGINS,
    OUTCOMES as RECORD_OUTCOMES,
)
from planet_express.checkout import NotACheckout, check_checkout
from planet_express.core import config
from planet_express.core.config_io import validate_config_text
from planet_express.execution.actions import LOG_CURSOR_HASH_LIMIT, LOG_TIMESTAMP_RE
from planet_express.integrations.rpc import REMOTE_RPC_SECONDS, RpcError, call
from planet_express.memory.models import SLUG_RE
from planet_express.web import (
    dashboard_data,
    mission_format,
    scruffy_net as casa_scruffy_net,
)
from planet_express.widgets.fetcher import WidgetFetcher


class DashboardSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure or app.config["DASHBOARD_HTTPS"]


class ConfigReloadWatch:
    """Reload the dashboard's workers when core has been handed a new config (T35).

    Config values (`paused_containers`, `backup_jobs`, ...) are module constants imported at
    worker start, and core cannot restart this separate, unprivileged service. So each request
    compares the config file's mtime with the last one seen; when the file no longer matches the
    bytes this worker loaded AND is valid, the worker sends SIGHUP to its gunicorn master once,
    which starts fresh workers (the app is not preloaded, so they re-import config) and retires
    the old ones gracefully. An invalid file is never followed: fresh workers would fail to import
    config and take the dashboard down (Codex review round 5, T35)."""

    def __init__(self, path, loaded_sha256, *, reload=None):
        self._path = path
        self._loaded = loaded_sha256
        self._reload = reload or (lambda: os.kill(os.getppid(), signal.SIGHUP))
        self._seen_mtime = None
        self._signalled = None

    def check(self) -> None:
        try:
            mtime = os.stat(self._path).st_mtime_ns
        except OSError:
            return
        if mtime == self._seen_mtime:
            return
        self._seen_mtime = mtime
        try:
            data = self._path.read_bytes()
        except OSError:
            return
        digest = hashlib.sha256(data).hexdigest()
        if digest in (self._loaded, self._signalled):
            return
        try:
            _model, errors = validate_config_text(data.decode("utf-8"))
        except UnicodeError:
            return
        if errors:
            return
        self._signalled = digest
        self._reload()


def _serving_process(proc: Path, getpid=os.getpid, getppid=os.getppid) -> int:
    """The process whose lifetime is "this dashboard": gunicorn's arbiter for a gunicorn worker (shared by every worker, and
    kept when a worker is re-spawned), this process otherwise (pe-scruffy's development server, tests)."""
    parent = getppid()
    try:
        if b"gunicorn" in (proc / str(parent) / "cmdline").read_bytes():
            return parent
    except OSError:
        pass
    return getpid()


def build_id(*, proc: Path = Path("/proc"), getpid=os.getpid, getppid=os.getppid) -> str:
    """Which running dashboard rendered a page, as an opaque 12-hex id (4.10.1). An open page that fetches a page with another
    id reloads, so the front end around its live regions is never older than the server.

    The boot and the serving process (its pid and start time). Every gunicorn worker of one arbiter gives the same id, a
    re-spawned worker too, so pages never reload in a loop; it changes on every restart of the dashboard, which is when new
    code takes effect (a deploy restarts it). Nothing here comes from the checkout, not even `__version__`: a worker
    re-spawned after a checkout but before the restart imports the new code, and anything taken from it would split the
    workers (review of 4.10.1). For the same reason a file changing on disk can neither split them nor fail a boot."""
    serving = _serving_process(proc, getpid, getppid)
    boot = _read(proc / "sys" / "kernel" / "random" / "boot_id").strip()
    # /proc/<pid>/stat field 22, the start time since boot: the 20th field after the ")" that ends the command name. With
    # the boot id it tells a restarted dashboard from an old one whose pid was reused.
    stat = _read(proc / str(serving) / "stat")
    fields = stat.rsplit(")", 1)[-1].split() if ")" in stat else []
    started = fields[19] if len(fields) > 19 else ""
    return hashlib.sha256("\0".join([boot, str(serving), started]).encode()).hexdigest()[:12]


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def _exact_time(when) -> str:
    """The exact local time behind an "ago" (the title on hover); '' when unreadable."""
    try:
        if isinstance(when, (int, float)) and not isinstance(when, bool):
            stamp = datetime.fromtimestamp(when, tz=timezone.utc)
        elif isinstance(when, str) and when.strip():
            stamp = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
            stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        else:
            return ""
    except (ValueError, OverflowError, OSError):
        return ""
    return stamp.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z").strip()


def register_template_helpers(app) -> None:
    """Everything templates/ needs beyond Flask's own globals.

    One function because several tests render these templates against a bare Flask app, and
    a template that reaches for a helper the test app never registered fails as an
    UndefinedError at render time -- which looks like a template bug, not a missing fixture.
    """
    def asset(filename):
        """url_for('static') plus the file's mtime, so a browser that cached cockpit.css or
        dashboard.js cannot keep running them against freshly deployed HTML. Without it an
        operator sees new markup styled by the old stylesheet until they hard-refresh, which
        is indistinguishable from a broken release."""
        url = url_for("static", filename=filename)
        try:
            return f"{url}?v={int((Path(app.static_folder or '') / filename).stat().st_mtime)}"
        except OSError:
            return url

    app.jinja_env.globals["asset"] = asset
    # The Missions/Memory nav links and the incident Investigate button follow the flag. Core is
    # authoritative (it answers "disabled" to every mission method); this only decides what to offer.
    app.jinja_env.globals["missions_enabled"] = lambda: bool(config.MISSIONS_ENABLED)
    # The install's own LAN domain for the topbar (it was hard-coded to the author's: every install showed it).
    app.jinja_env.globals["lan_domain"] = lambda: config.LAN_ONLY_DOMAIN
    app.jinja_env.globals["pe_version"] = __version__     # the signed-in footer (4.10); /login does not show it
    # Pages that refresh themselves compare it with a freshly fetched page and reload on a deploy (4.10.1). Once per app.
    app.jinja_env.globals["pe_build"] = build_id()
    app.jinja_env.globals["console_enabled"] = lambda: bool(config.MISSIONS_ENABLED and config.MISSIONS.console.enabled)
    app.add_template_filter(extract_host)
    app.add_template_filter(_extra_host_count, "extra_host_count")
    app.add_template_filter(dashboard_data.ago, "ago")
    app.add_template_filter(_exact_time, "exact_time")
    app.add_template_filter(mission_format.format_scope, "format_scope")
    app.add_template_filter(mission_format.format_check_spec, "format_check_spec")
    app.add_template_filter(mission_format.format_verification_result, "format_verification_result")
    app.add_template_filter(mission_format.format_artifact, "format_artifact")
    app.add_template_filter(mission_format.format_event, "format_event")
    app.add_template_filter(mission_format.format_memory_card, "format_memory_card")
    app.add_template_filter(mission_format.raw_json, "raw_json")


class DashboardConfigError(RuntimeError):
    """The dashboard's environment is unusable (secret or operator variables). An ordinary exception, not SystemExit:
    gunicorn re-spawns a worker that raised SystemExit forever, and halts on this one ("Worker failed to boot", 4.10)."""


def create_app(environ=None, *, rpc_call=None, clock=time.time, host_cache=None) -> Flask:
    check_checkout(config.REPO_ROOT)            # templates/ and static/ come from the checkout (4.9: editable installs only)
    environ = os.environ if environ is None else environ
    secret = environ.get("PE_DASHBOARD_SECRET_KEY", "")
    if len(secret) < 32:
        raise DashboardConfigError("PE_DASHBOARD_SECRET_KEY must contain at least 32 characters")
    try:
        operators = web_auth.load_operators(environ)
    except ValueError:
        raise DashboardConfigError("Invalid PE_OPERATORS or PE_OPERATOR_* credential variables") from None
    if not operators:
        raise DashboardConfigError("PE_OPERATORS must name at least one operator")
    # The repo root, not this module's directory: templates/ and static/ sit at the top of the checkout, and Flask looks for them
    # beside the module that names the app. Before 4.8 that was the root itself (docs/designs/v4.8-package-the-agents.md).
    app = Flask(__name__, root_path=str(config.REPO_ROOT))
    app.config.update(SECRET_KEY=secret, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict",
                      DASHBOARD_HTTPS=environ.get("CASA_DASHBOARD_HTTPS") == "1")
    app.session_interface = DashboardSessionInterface()
    rpc_call = rpc_call or partial(call, config.RPC_SOCKET)
    # Bind the trust flag to this exact token; a missing marker never extends its lifetime.
    trust_signer = URLSafeSerializer(secret, salt="pe-device-trust")
    epochs = {}

    def rpc(method, operator, **params):
        response = rpc_call("auth." + method, {"operator": operator, **params})
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise RpcError("Authentication unavailable")
        result = response.get("result")
        if not isinstance(result, dict) or result.get("ok") is False:
            raise RpcError("Authentication unavailable")
        return result

    def epoch(operator, *, fresh=False):
        now = clock()
        cached = epochs.get(operator)
        if not fresh and cached and 0 <= now - cached[1] < 60:
            return cached[0]
        value = rpc("device_epoch", operator).get("epoch")
        if type(value) is not int or value < 0:
            raise RpcError("Invalid device epoch")
        epochs[operator] = (value, now)
        return value

    def core(method, params, timeout=None):
        response = rpc_call(method, params) if timeout is None else rpc_call(method, params, timeout=timeout)
        if not isinstance(response, dict):
            raise RpcError("Core unavailable")
        if response.get("ok") is not True:
            error = response.get("error")
            code = error.get("code") if isinstance(error, dict) else "internal"
            failure = RpcError("Core request failed", code)
            # The Console's refusals are written for the operator ("5 conversations are open: archive one first"): keep the text.
            failure.detail = error.get("message") if isinstance(error, dict) and isinstance(error.get("message"), str) else None
            raise failure
        result = response.get("result")
        if not isinstance(result, (dict, list)):
            raise RpcError("Core unavailable")
        return result

    def is_console_request():
        return request.path.startswith("/api/console")

    def is_json_request():
        # This list is not only about response format: POST CSRF is checked for exactly the
        # paths it matches (see the auth hook below), so a JSON route left out of it is a
        # route with no CSRF check. /api/scan starts a host-wide scan and belongs here.
        return (is_console_request() or request.path.startswith("/api/containers/")
                or request.path.startswith("/api/approvals")
                or request.path.startswith("/api/executions/")
                or request.path.startswith("/api/incidents")
                or request.path.startswith("/api/scan")
                or request.path.startswith("/api/canary/")
                or request.path.startswith("/api/elevate")
                or request.path.startswith("/api/stacks/")
                or request.path.startswith("/api/hosts/")          # level 3: another host's controls (CSRF, JSON 401)
                or request.path.startswith("/api/updates/")        # 3B: the drawer's UPDATE (CSRF, JSON 401)
                or request.path.startswith("/api/config"))

    def check_csrf():
        expected = session.get("csrf_token", "")
        supplied = request.form.get("csrf_token", "")
        if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
            if is_json_request():
                return jsonify(error="Invalid CSRF token"), 400
            abort(400)

    def cookie_options():
        return {"httponly": True, "samesite": "Strict",
                "secure": request.is_secure or app.config["DASHBOARD_HTTPS"]}

    def elevated_operator():
        """The operator this request is elevated as, or None.

        Re-derived per request from the marker, the device token it is bound to, and the
        operator's current epoch -- never from the presence of a cookie. A passphrase change
        bumps the epoch, which revokes every outstanding marker without touching them.
        """
        token = request.cookies.get("pe_auth", "")
        known = operators.get(getattr(g, "operator", None))
        if known is None:
            return None
        read = web_auth.read_elevation(secret, request.cookies.get("pe_elevated", ""),
                                       token, clock(), credential=known.passphrase_hash)
        if read is None:
            return None
        operator, marker_epoch, first = read
        # fresh=True: the 60-second epoch cache is fine for deciding whether a page renders,
        # and not fine here. Revoking an operator has to stop an R2 or R3 at once, not within
        # a minute -- a minute is long enough to take a stack down.
        if operator != known.name or epoch(operator, fresh=True) != marker_epoch:
            return None
        # The material for a refresh, but not the refresh itself: the window slides when an
        # elevated action HAPPENED, not when one was attempted. A route confirms by calling
        # elevation_acted(). Defaulting the other way is how a session stays alive on nothing
        # but rejected submissions -- config.apply answers 200 for `conflict`, `locked` and
        # `invalid` alike, so "the response was not an error" does not mean anything was done.
        # Forgetting to confirm costs an early re-prompt; forgetting to decline would cost the
        # idle expiry altogether.
        g.elevation_material = (operator, marker_epoch, first)
        return operator

    def elevation_acted():
        """Slide the elevation window: this request did the thing it was elevated for."""
        material = getattr(g, "elevation_material", None)
        if material is not None:
            g.refresh_elevation = material

    def require_elevation():
        """None when this request may run a step above the unelevated ceiling, else a 403.

        403 and a typed reason, never a redirect: these arrive from fetch(), and a redirect
        would put the login page's HTML into a JSON handler.
        """
        if elevated_operator() is not None:
            return None
        return jsonify(error="This action needs your passphrase again.",
                       reason="elevation_required"), 403

    # The seam the stack-control slice calls, and the one these can be tested through while
    # nothing uses them yet. A security boundary that lands untested because it has no caller
    # is a boundary nobody has checked.
    app.require_elevation = require_elevation
    app.elevated_operator = elevated_operator
    app.elevation_acted = elevation_acted

    def clear_auth(response):
        for name in ("pe_auth", "pe_auth_trust", "pe_elevated"):
            response.delete_cookie(name, **cookie_options())
        return response

    def csrf_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    register_template_helpers(app)

    # The other hosts are read by Core over SSH (state/hosts.json); this process only reads that file.
    fleet_cache = host_cache or Fleet(config.MULTI_HOST, config.STATE_HOSTS, local_containers=_local_container_count)

    def airlock(state="default", status=None, note=None):
        status = status or {}
        seconds = max(0, math.ceil((status.get("locked_until") or clock()) - clock()))
        return render_template("login.html", state=state, seconds=seconds,
                               countdown=f"{seconds // 60:02d}:{seconds % 60:02d}",
                               remaining=status.get("remaining_attempts", 0), note=note,
                               domain=config.LAN_ONLY_DOMAIN, bot=config.telegram_bot_username(),
                               next_path=safe_next(request.values.get("next", "/")))

    @app.errorhandler(RpcError)
    def unavailable(error):
        if is_console_request():
            detail = getattr(error, "detail", None)
            status, message = {"bad_request": (400, detail or "That request was not valid."), "not_found": (404, "That confirmation or run no longer exists." if ("/confirm/" in request.path or "/run/" in request.path)
                                                else "That conversation no longer exists."),
                               "conflict": (409, detail or "That cannot be done right now."), "forbidden": (403, "That is not allowed."),
                               "stale": (409, detail or "That was out of date. Look at it again."),
                               "no_backup": (409, detail or "That scope has no recent verified backup."),
                               "elevation_required": (403, detail or "That needs an elevated session. Elevate with your passphrase, then try again."),
                               "disabled": (503, "Missions are disabled on this host."),
                               "unavailable": (503, detail or "The Console is not available on this host.")}.get(
                                   error.code, (503, "The Console is unavailable; try again shortly."))
            return jsonify(error=message, code=error.code), status
        if request.path.startswith("/api/config"):
            return jsonify(error="Config unavailable; try again shortly"), 503
        if request.path.startswith("/api/containers/"):
            status, message = {"bad_request": (400, "Invalid container request"),
                               "not_found": (404, "Container not found")}.get(
                                   error.code, (503, "host slow, retry"))
            return jsonify(error=message), status
        if request.path.startswith("/api/stacks/"):
            status, message = {"bad_request": (400, "Invalid stack request"),
                               "not_found": (404, "Stack not found")}.get(
                                   error.code, (503, "host slow, retry"))
            return jsonify(error=message), status
        if request.path.startswith("/api/updates/"):
            status, message = {"bad_request": (400, "Invalid update request"),
                               "not_found": (404, "Not found")}.get(error.code, (503, "host slow, retry"))
            return jsonify(error=message), status
        if request.path.startswith("/api/hosts/"):
            status, message = {"bad_request": (400, "Invalid request for another host"),
                               "not_found": (404, "Not found")}.get(error.code, (503, "host slow, retry"))
            return jsonify(error=message), status
        if request.path.startswith("/api/elevate"):
            return jsonify(error="Authentication unavailable; try again shortly",
                           reason="unavailable"), 503
        if request.path.startswith("/api/approvals"):
            status, message = {"bad_request": (400, "Invalid approval request"),
                               "not_found": (404, "Approval not found")}.get(
                                   error.code, (503, "Approvals unavailable; try again shortly"))
            return jsonify(error=message), status
        if request.path.startswith("/api/executions/"):
            status, message = {"bad_request": (400, "Invalid execution request"),
                               "not_found": (404, "Execution not found")}.get(
                                   error.code, (503, "Execution unavailable; try again shortly"))
            return jsonify(error=message), status
        if request.path.startswith("/api/canary/"):
            status, message = {"bad_request": (400, "Invalid rollback window request")}.get(
                error.code, (503, "Core unavailable; try again shortly"))
            return jsonify(error=message), status
        if request.path.startswith("/api/incidents"):
            status, message = {"bad_request": (400, "Invalid incident request"),
                               "not_found": (404, "Incident not found"),
                               "disabled": (404, "Missions are disabled"),
                               **({"internal": (500, "Could not open the investigation")}
                                  if request.path.endswith("/investigate") else {})}.get(
                                   error.code, (503, "Incidents unavailable; try again shortly"))
            return jsonify(error=message), status
        if request.path.startswith("/api/scan"):
            status, message = {"bad_request": (400, "Invalid scan request"),
                               "unavailable": (503, "Scanning is unavailable")}.get(
                                   error.code, (503, "Core unavailable; try again shortly"))
            return jsonify(error=message), status
        # Fail closed for this request only: keep the cookies, so a core restart doesn't
        # sign every operator out.
        return app.make_response((airlock("unavailable"), 503))

    config_watch = ConfigReloadWatch(config.CONFIG_FILE, config.CONFIG_SHA256)

    @app.before_request
    def follow_config_changes():
        # Only a gunicorn worker has a master to signal; never the test client or a dev server.
        if request.environ.get("SERVER_SOFTWARE", "").startswith("gunicorn"):
            config_watch.check()

    @app.before_request
    def authenticate():
        if request.method == "POST" and not is_json_request():
            check_csrf()
        public = ((request.path == "/login" and request.method in {"GET", "POST"})
                  or (request.path == "/login/notify" and request.method == "POST")
                  or (request.path == "/api/widget" and request.method == "GET")
                  or request.path.startswith("/static/"))
        if public:
            return None
        token = request.cookies.get("pe_auth", "")
        try:
            trust = trust_signer.loads(request.cookies.get("pe_auth_trust", ""))
        except BadData:
            trust = None
        valid_trust = (isinstance(trust, dict) and type(trust.get("t")) is bool
                       and trust.get("token") == hashlib.sha256(token.encode()).hexdigest())
        identity = web_auth.read_device_token(
            secret, token, clock(), max_age=30 * 86400 if valid_trust and trust["t"] else 12 * 3600
        ) if valid_trust else None
        if identity and identity[0] in operators and epoch(identity[0]) == identity[1]:
            g.operator = identity[0]
            if request.method == "POST" and is_json_request():
                error = check_csrf()
                if error is not None:
                    return error
            csrf_token()
            return None
        if is_json_request():
            return clear_auth(app.make_response((jsonify(error="Authentication required"), 401)))
        return clear_auth(redirect(url_for("login", next=request.path)))

    @app.after_request
    def refresh_elevation(response):
        pending = getattr(g, "refresh_elevation", None)
        if pending is not None and response.status_code < 400:
            operator, marker_epoch, first = pending
            response.set_cookie(
                "pe_elevated",
                web_auth.make_elevation(secret, operator, marker_epoch,
                                        request.cookies.get("pe_auth", ""), clock(),
                                        credential=operators[operator].passphrase_hash,
                                        first=first),
                **cookie_options())
        return response

    @app.after_request
    def private_response(response):
        if (not request.path.startswith("/static/")
                and not request.path.startswith("/icons/")
                and request.path != "/api/widget"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def failed(operator):
        status = rpc("record_failure", operator, client_ip=request.remote_addr)
        if status["locked"] and operator != "?":
            session["locked_operator"] = operator  # see the existing-lock branch in login()
        return airlock("locked" if status["locked"] else "rejected", status)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        csrf_token()
        if request.method == "GET":
            status = rpc("status", "?", client_ip=request.remote_addr)
            return airlock("locked" if status["locked"] else "default", status)
        status = rpc("status", "?", client_ip=request.remote_addr)
        if status["locked"]:
            return airlock("locked", status)
        matches = [op for op in operators.values() if web_auth.verify_passphrase(
            op.passphrase_hash, request.form.get("passphrase", ""))]
        if len(matches) != 1:
            return failed("?")
        op = matches[0]
        status = rpc("status", op.name, client_ip=request.remote_addr)
        if status["locked"]:
            # Signed session, set only after the passphrase matched: NOTIFY must ask core about
            # this operator's lock, which "?" + IP can't see (Codex review, T13b).
            session["locked_operator"] = op.name
            return airlock("locked", status)
        step = web_auth.verify_totp(op.totp_secret, request.form.get("code", ""), clock())
        if step is None or rpc("consume_totp_step", op.name, step=step).get("accepted") is not True:
            return failed(op.name)
        rpc("record_success", op.name, client_ip=request.remote_addr)
        token = web_auth.make_device_token(secret, op.name, epoch(op.name, fresh=True), clock())
        trusted = request.form.get("trust") == "on"
        marker = trust_signer.dumps({"t": trusted, "token": hashlib.sha256(token.encode()).hexdigest()})
        response = redirect(safe_next(request.form.get("next", "/")))
        for name, value in (("pe_auth", token), ("pe_auth_trust", marker)):
            response.set_cookie(name, value, max_age=30 * 86400 if trusted else None, **cookie_options())
        session.clear()
        csrf_token()
        return response

    @app.post("/api/elevate")
    def elevate():
        """Re-enter the passphrase to unlock the higher-risk steps for a short window (T47).

        The passphrase and not TOTP: reaching for the phone is what this work removes. What it
        answers is a browser someone walked up to while it held a 30-day trust cookie.

        Counted by the same lockout as the login form. Without that this is an unlimited
        passphrase oracle for anyone holding a session -- the one attacker it exists to stop.
        """
        operator = operators.get(g.operator)
        if operator is None:
            return jsonify(error="Unknown operator"), 403
        # First, before the submitted passphrase is looked at or a failure recorded. The
        # device token carries the epoch it was minted under, and this worker may have
        # authenticated it from a cache up to a minute stale. Checking later would leave a
        # revoked browser a working passphrase oracle for that minute -- a wrong guess
        # answering "rejected" and a right one "stale_session" is an answer either way -- and
        # would let it spend the real operator's lockout budget doing it.
        token = request.cookies.get("pe_auth", "")
        current = epoch(operator.name, fresh=True)
        identity = web_auth.read_device_token(secret, token, clock())
        if identity is None or identity[1] != current:
            return jsonify(error="Sign in again.", reason="stale_session"), 401
        status = rpc("status", operator.name, client_ip=request.remote_addr)
        if status["locked"]:
            return jsonify(error="Too many attempts. Locked.", reason="locked",
                           locked_until=status.get("locked_until")), 429
        if not web_auth.verify_passphrase(operator.passphrase_hash,
                                          request.form.get("passphrase", "")):
            after = rpc("record_failure", operator.name, client_ip=request.remote_addr)
            if after.get("locked"):
                # The attempt that crosses the threshold answers like the already-locked
                # branch above, rather than a plain rejection with the fact buried in a flag:
                # otherwise the countdown only appears once the operator tries again, which
                # is the moment they are least inclined to.
                return jsonify(error="Too many attempts. Locked.", reason="locked",
                               locked_until=after.get("locked_until")), 429
            return jsonify(error="That passphrase was not right.", reason="rejected",
                           remaining_attempts=after.get("remaining_attempts")), 403
        rpc("record_success", operator.name, client_ip=request.remote_addr)
        now = clock()
        response = jsonify(ok=True, expires_in=web_auth.ELEVATION_SECONDS)
        response.set_cookie(
            "pe_elevated",
            web_auth.make_elevation(secret, operator.name, current, token, now,
                                    credential=operator.passphrase_hash),
            **cookie_options())
        return response

    @app.post("/login/notify")
    def notify():
        operator = session.get("locked_operator")
        operator = operator if operator in operators else "?"
        result = rpc("notify_locked", operator, client_ip=request.remote_addr)
        if result.get("reason") == "not_locked":
            session.pop("locked_operator", None)
            return redirect(url_for("login"))
        status = rpc("status", operator, client_ip=request.remote_addr)
        return airlock("locked", status, "Notification sent." if result.get("sent")
                       else "Notification already sent.")

    @app.post("/logout")
    def logout():
        session.clear()
        return clear_auth(redirect(url_for("login")))

    @app.get("/api/config")
    def config_get():
        return jsonify(core("config.get", {}))

    @app.post("/api/config/validate")
    def config_validate():
        return jsonify(core("config.validate", {"text": request.form.get("text", "")}))

    # The fields whose change needs an elevated session. `autonomy` is the one that matters
    # most: it holds the direct-request ceiling, so without this an unelevated operator could
    # raise their own ceiling and then use it -- the whole gate undone in one edit. The other
    # two are in the same class of consequence, so they are treated the same way.
    ELEVATED_CONFIG_FIELDS = frozenset({"autonomy", "sudo_allowlist", "forbidden_stacks"})

    @app.post("/api/config/apply")
    def config_apply():
        text = request.form.get("text", "")
        # Asked before applying, and about this exact text: core reports which fields a change
        # touches, so whether elevation is needed is read off the change rather than guessed
        # from who is asking.
        checked = core("config.validate", {"text": text})
        touched = checked.get("changed_fields") if isinstance(checked, dict) else None
        if not isinstance(touched, list):
            # No answer about what changes means no basis for letting it through unelevated.
            # `error` alone, like every other answer from these routes: the config surface
            # deliberately says nothing more than that when something fails.
            return jsonify(error="Could not tell what this change touches; try again."), 503
        # Minus whatever is already locked, mirroring core's order: a field the sensitive-edits
        # switch forbids outright cannot be applied at all, so asking for the passphrase first
        # spends lockout attempts to arrive at "locked" anyway.
        blocked = checked.get("locked_fields") if isinstance(checked, dict) else None
        needs_elevation = ELEVATED_CONFIG_FIELDS.intersection(touched).difference(
            blocked if isinstance(blocked, list) else [])
        elevated = elevated_operator() is not None
        if needs_elevation and not elevated:
            # Asked here only so the prompt appears before the draft is submitted. Core makes
            # the real decision, inside the lock, against the comparison it actually writes --
            # this one reads the live file at a different instant and cannot be authoritative.
            return jsonify(error="This action needs your passphrase again.",
                           reason="elevation_required"), 403
        applied = core("config.apply", {
            "text": text,
            "base_sha256": request.form.get("base_sha256", ""),
            "operator": g.operator,
            "elevated": elevated,
        })
        if isinstance(applied, dict):
            if applied.get("status") == "elevation_required":
                # Core decided this needs elevation although the pre-check did not: the live
                # config changed between the two reads. Answered as the same typed 403 the
                # pre-check uses, so the browser prompts and retries instead of reporting an
                # unknown outcome for something it can actually recover from.
                return jsonify(error="This action needs your passphrase again.",
                               reason="elevation_required"), 403
            # Only a change that landed AND needed elevation slides the window. `invalid`,
            # `conflict` and `locked` all answer 200, so the status is the only thing that
            # says whether anything happened -- and an ordinary edit to `links` should not
            # keep a privileged window alive just because the operator happened to hold one.
            landed = applied.get("changed_fields") or []
            if (applied.get("status") == "activating"
                    and ELEVATED_CONFIG_FIELDS.intersection(landed)):
                elevation_acted()
        return jsonify(applied)

    def container_target(stack, service):
        if any(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value) is None
               for value in (stack, service)):
            if is_json_request():
                raise RpcError("Container not found", "not_found")
            abort(404)
        return {"stack": stack, "service": service}

    @app.get("/containers/<stack>/<service>")
    def container_detail(stack, service):
        container_target(stack, service)
        # container_for() maps stack/service to the container the last scan recorded; the
        # icon map is keyed by container, same as the drawer's.
        container = dashboard_data.container_for(stack, service)
        icon = _container_icons().get(container) if container else None
        return render_template("container.html", stack=stack, service=service,
                               operator=g.operator, icon=icon,
                               mono=dashboard_data.icon_monogram(service))

    @app.get("/icons/<slug>")
    def container_icon(slug):
        """An app icon, from disk. Never fetches: an uncached slug is a 404 and a monogram.

        Behind the login gate like everything else -- which icons exist says which apps run
        here, and there is no reason to answer that before someone signs in.
        """
        path = icon_cache().path_for(slug)
        if path is None:
            abort(404)
        response = send_file(path, mimetype="image/png", conditional=True)
        # no-cache, not max-age: the browser must ask every time, so the login gate above is
        # checked every time. A stored icon would otherwise stay readable on a shared machine
        # for as long as it was fresh -- after the operator logged out -- which is the exact
        # question this route is behind the gate to avoid answering. conditional=True still
        # answers the revalidation with a 304, so the bytes cross the wire once.
        response.headers["Cache-Control"] = "private, no-cache"
        return response

    @app.get("/api/containers/<stack>/<service>/links")
    def container_links(stack, service):
        """OPEN ↗ / WEB ↗ for the detail header (v2.2 C): the same links the Overview drawer
        shows. Fetched after the page renders, so a slow Traefik or core never holds up the
        detail view -- it only delays two buttons."""
        container_target(stack, service)
        links = {"lan": None, "web": None, "launchable": False, "host": None}
        container = dashboard_data.container_for(stack, service)
        if container:
            try:
                enforced = dashboard_data.parse_enforced(core("config.enforced", {}))
            except Exception:  # noqa: BLE001 -- the header loses its buttons, nothing else
                enforced = None
            urls, _owners = _launch_links(core, casa_scruffy_net.fetch_traefik_routers(), enforced)
            links = dashboard_data.split_links(urls.get(container))
        return jsonify(links)

    @app.get("/api/containers/<stack>/<service>")
    def container_get(stack, service):
        return jsonify(core("query.container", container_target(stack, service)))

    # One per process: its 30s cache is what keeps "fetch when the detail view opens" from
    # becoming a poll of every app's API. Keys come from this process's environment (the
    # dashboard env file) and never into a response.
    widget_fetcher = WidgetFetcher(env=environ)

    @app.get("/api/containers/<stack>/<service>/widget")
    def container_widget(stack, service):
        params = container_target(stack, service)
        key = (stack, service)
        # A fresh answer costs neither core nor the app anything. Only a miss asks core where
        # the API is -- fresh, because the address it hands over is where a key will go.
        answer = widget_fetcher.cached(key)
        if answer is None:
            asked = widget_fetcher.now()
            answer = widget_fetcher.fetch(
                core("query.widget_target", params), key, asked,
                # Re-read immediately before the key is sent: the address in that answer is
                # where a credential goes, and a bridge address freed by a recreate is reused.
                reverify=lambda: core("query.widget_target", params))
        return jsonify(answer)

    # POST, not GET: a cursor can carry up to LOG_CURSOR_HASH_LIMIT (1000) dedupe hashes, and ~180 of
    # them in a query string already exceed gunicorn's default 4094-byte request line — every later
    # poll would fail before reaching Flask and the log stream would freeze until reload (Codex
    # review, T30). A form body has no such limit and CSRF is already enforced on /api/containers/.
    @app.post("/api/containers/<stack>/<service>/logs")
    def container_logs(stack, service):
        params = container_target(stack, service)
        cursor = request.form.get("cursor")
        if cursor:
            if LOG_TIMESTAMP_RE.fullmatch(cursor) is None:
                return jsonify(error="Invalid cursor"), 400
            params["cursor"] = cursor
        hashes = request.form.getlist("hash")[:LOG_CURSOR_HASH_LIMIT]
        if any(re.fullmatch(r"[0-9a-f]{16}", value) is None for value in hashes):
            return jsonify(error="Invalid cursor hashes"), 400
        params["cursor_hashes"] = hashes
        return jsonify(core("logs.tail", params))

    def _requested(answer):
        """An action.request answer, with core's elevation refusal turned into a typed 403.

        Core decides, against the risk it computed for the action -- the dashboard keeps no
        copy of which actions need a passphrase, because every time that rule has lived in two
        places in this feature the second copy is the one that went stale. This only
        translates, so the browser can prompt and retry rather than showing a refusal it could
        recover from.
        """
        if not isinstance(answer, dict):
            return jsonify(answer)
        if answer.get("outcome") == "elevation_required":
            return jsonify(error=answer.get("message") or "This needs your passphrase again.",
                           reason="elevation_required"), 403
        # Renewed only when the action actually needed elevation, which core reports -- not
        # whenever a request succeeds while the operator happens to hold a window. Otherwise
        # restarting containers all afternoon keeps a privileged session alive, which is the
        # one thing the idle expiry exists to stop.
        if answer.get("outcome") == "started" and answer.get("used_elevation"):
            elevation_acted()
        return jsonify(answer)

    @app.post("/api/containers/<stack>/<service>/restart")
    def container_restart(stack, service):
        return _requested(core("action.request", {
            **container_target(stack, service), "action": "docker.restart_service",
            "operator": g.operator, "elevated": elevated_operator() is not None,
        }))

    # Stack control (T47). The steps have existed since slice 5b-5; what was missing was a way
    # to ask for them that is not a chat message.
    #
    # No per-service START / STOP, though the spec's sketch had them: the action registry holds
    # RESTART_SERVICE and the stack actions and nothing else. `service.start` and
    # `service.stop` exist as runbook STEPS, but reaching them means adding entries to the
    # action catalogue, and adding an action adds a capability. That is a spec of its own, not
    # something to slip in behind a pair of buttons.
    _STACK_ACTIONS = {"up": "compose.up_stack", "down": "compose.down_stack"}

    @app.post("/api/stacks/<stack>/<what>")
    def stack_action(stack, what):
        action = _STACK_ACTIONS.get(what)
        if action is None or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", stack) is None:
            raise RpcError("Stack not found", "not_found")
        return _requested(core("action.request", {
            "action": action, "stack": stack, "operator": g.operator,
            "elevated": elevated_operator() is not None,
        }))

    # Multi-host level 3: the Hosts tab's controls for another host's containers and stacks. Core decides everything (the
    # policy, elevation, the binding over SSH); this only shapes the request and waits longer than the local 5 s.
    _REMOTE_CONTAINER_STEPS = {"restart": "service.restart", "start": "service.start", "stop": "service.stop",
                               "restart-plain": "container.restart"}
    _REMOTE_STACK_STEPS = {"up": "stack.up", "down": "stack.down"}
    _REMOTE_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}"

    @app.post("/api/hosts/<host>/containers/<container>/<what>")
    def remote_container_action(host, container, what):
        step = _REMOTE_CONTAINER_STEPS.get(what)
        if step is None or not re.fullmatch(_REMOTE_NAME, host) or not re.fullmatch(_REMOTE_NAME, container):
            raise RpcError("Not found", "not_found")
        return _requested(core("action.remote", {
            "step": step, "host": host, "container": container, "operator": g.operator,
            "elevated": elevated_operator() is not None}, timeout=REMOTE_RPC_SECONDS))

    @app.post("/api/hosts/<host>/stacks/<stack>/<what>")
    def remote_stack_action(host, stack, what):
        step = _REMOTE_STACK_STEPS.get(what)
        if step is None or not re.fullmatch(_REMOTE_NAME, host) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", stack):
            raise RpcError("Not found", "not_found")
        return _requested(core("action.remote", {
            "step": step, "host": host, "stack": stack, "operator": g.operator,
            "elevated": elevated_operator() is not None}, timeout=REMOTE_RPC_SECONDS))

    # 3B §9: the drawer's UPDATE asks Core for an approval card (never a direct run), here or on another host.
    def _update(stack, service, host=None):
        if not all(re.fullmatch(_REMOTE_NAME, v) for v in (stack, service, *((host,) if host else ()))):
            raise RpcError("Not found", "not_found")
        params = {"stack": stack, "service": service, "operator": g.operator} | ({"host": host} if host else {})
        return jsonify(core("update.propose", params, timeout=REMOTE_RPC_SECONDS))

    @app.post("/api/updates/<stack>/<service>")
    def update_propose(stack, service):
        return _update(stack, service)

    @app.post("/api/hosts/<host>/updates/<stack>/<service>")
    def remote_update_propose(host, stack, service):
        return _update(stack, service, host)

    def action_id(value, kind):
        if re.fullmatch(r"[0-9a-f]{12}", value) is None:
            raise RpcError(f"{kind} not found", "not_found")
        return value

    def approval_for_web(item):
        if item.get("status") == "denied":
            actor = item.get("decided_by") or "unknown"
            item = dict(item)
            item.setdefault("denial_reason", "Refused by current policy."
                            if actor == "policy" else f"Denied by {actor}.")
        return item

    @app.get("/api/approvals")
    def approvals_get():
        proposals = core("proposal.list_pending", {})
        # proposal.list_pending intentionally exposes a compact card shape. Fetch each full
        # approval so the browser receives declared capabilities instead of inferring them.
        pending = [approval_for_web(core("approval.get", {"approval_id": item["id"]}))
                   for item in proposals]
        recent = [approval_for_web(item)
                  for item in core("approval.list_recent", {"limit": 20})]
        recent_ids = {item["id"] for item in recent}
        pending = [item for item in pending
                   if item.get("status") == "pending" and item.get("id") not in recent_ids]
        return jsonify(pending=pending, recent=recent)

    @app.get("/api/approvals/<approval_id>")
    def approval_get(approval_id):
        return jsonify(approval_for_web(core("approval.get", {
            "approval_id": action_id(approval_id, "Approval"),
        })))

    @app.post("/api/approvals/<approval_id>/decide")
    def approval_decide(approval_id):
        approval_id = action_id(approval_id, "Approval")
        approve = request.form.get("approve")
        if approve not in {"0", "1"}:
            return jsonify(error="Invalid approval decision"), 400
        return jsonify(core("approval.decide", {
            "approval_id": approval_id, "approve": approve == "1", "decided_by": g.operator,
        }))

    @app.get("/api/executions/<execution_id>")
    def execution_get(execution_id):
        return jsonify(core("execution.get_status", {
            "execution_id": action_id(execution_id, "Execution"),
        }))

    @app.get("/api/incidents")
    def incidents_get():
        status = request.args.get("status", "open")
        raw_limit = request.args.get("limit", "20")
        if status not in {"open", "resolved", "all"} or re.fullmatch(r"[0-9]{1,3}", raw_limit) is None:
            return jsonify(error="Invalid incident request"), 400
        limit = int(raw_limit)
        if not 1 <= limit <= 100:
            return jsonify(error="Invalid incident request"), 400
        return jsonify(core("incident.list", {"status": status, "limit": limit}))

    @app.get("/api/incidents/<incident_id>")
    def incident_get(incident_id):
        if re.fullmatch(r"[0-9a-f]{12}", incident_id) is None:
            raise RpcError("Invalid incident ID", "bad_request")
        return jsonify(core("incident.get", {
            "incident_id": incident_id,
        }))

    @app.post("/api/incidents/<incident_id>/propose")
    def incident_propose(incident_id):
        if re.fullmatch(r"[0-9a-f]{12}", incident_id) is None:
            raise RpcError("Invalid incident ID", "bad_request")
        return jsonify(core("incident.propose", {
            "incident_id": incident_id, "operator": g.operator,
        }, timeout=REMOTE_RPC_SECONDS))       # an incident on another host is bound over SSH

    @app.post("/api/incidents/<incident_id>/dismiss")
    def incident_dismiss(incident_id):
        if re.fullmatch(r"[0-9a-f]{12}", incident_id) is None:
            raise RpcError("Invalid incident ID", "bad_request")
        return jsonify(core("incident.dismiss", {
            "incident_id": incident_id, "operator": g.operator,
        }))

    @app.post("/api/scan")
    def scan_start():
        """Run the same full pipeline Telegram's /check runs.

        The SCAN control was an <a href="/"> that reloaded the page. Core answers
        synchronously -- "started", or "busy" with the reason -- because whoever pressed the
        button is looking at it now, not at Telegram.
        """
        return jsonify(core("scan.start", {"operator": g.operator}))

    @app.post("/api/executions/<execution_id>/abort")
    def execution_abort(execution_id):
        return jsonify(core("execution.abort", _execution_control(execution_id)))

    @app.post("/api/executions/<execution_id>/rollback")
    def execution_rollback(execution_id):
        return jsonify(core("execution.rollback", _execution_control(execution_id)))

    @app.post("/api/canary/<execution_id>/<int:step_n>/settle")
    def canary_settle(execution_id, step_n):
        if re.fullmatch(r"[0-9a-f]{12}", execution_id) is None:
            raise RpcError("Invalid execution ID", "bad_request")
        # Releasing a held window lets the next prune remove the only image that can restore the
        # service, so a session that was merely signed in -- a walked-up trusted browser -- may not
        # do it without the passphrase again (Codex; T47).
        denied = require_elevation()
        if denied is not None:
            return denied
        settled = core("canary.settle", {
            "execution_id": execution_id, "step_n": step_n, "operator": g.operator})
        if settled.get("outcome") == "settled":
            elevation_acted()
        return jsonify(settled)

    @app.post("/api/executions/<execution_id>/<int:step_n>/checked")
    def unknown_step_checked(execution_id, step_n):
        """The operator checked an unknown outcome on another host by hand (4.13.1). It can close a held rollback window
        with it, which releases the old image, so it asks for the passphrase like SETTLE."""
        if re.fullmatch(r"[0-9a-f]{12}", execution_id) is None:
            raise RpcError("Invalid execution ID", "bad_request")
        denied = require_elevation()
        if denied is not None:
            return denied
        done = core("execution.acknowledge_unknown", {
            "execution_id": execution_id, "step_n": step_n, "operator": g.operator})
        if done.get("outcome") == "acknowledged":
            elevation_acted()
        return jsonify(done)

    def _execution_control(execution_id):
        if re.fullmatch(r"[0-9a-f]{12}", execution_id) is None:
            raise RpcError("Invalid execution ID", "bad_request")
        return {"execution_id": execution_id, "operator": g.operator}

    @app.get("/executions/<execution_id>")
    def execution_page(execution_id):
        return render_template("execution.html", execution_id=execution_id)

    register_mission_pages(app, core, fleet_cache)
    register_console_pages(app, core)
    app.add_url_rule("/", "index", partial(index, core, fleet_cache))
    app.add_url_rule("/hosts", "hosts", partial(hosts, fleet_cache, core))
    app.add_url_rule("/api/widget", view_func=widget)
    return app


_MISSION_NOTICES = {
    "cancel_requested": "Cancel requested. The supervisor will stop the session and confirm it is gone.",
    "cancelled": "Mission cancelled.",
    "done": "Marked done. The conversation closes as completed; nothing on the host was changed.",
    "not_conversation": "That mission is not a Console conversation: cancel it, or decide it below.",
    "in_conversation": "This run belongs to a Console conversation: decide it there.",
    "console_unavailable": "The Console is not available right now. Try again in a moment.",
    "conflict": "That mission is already closed.",
    "not_found": "That mission no longer exists.",
    "disabled": "Missions are disabled on this host.",
    "approved": "Approval recorded.",
    "denied": "Mission denied and closed.",
    "rolled_back": "Rollback finished. Check the mission status below.",
    "rechecking": "PE is running its checks again. The result shows below when it lands.",
    "kept": "Kept what the run changed and closed it. PE's checks had not passed; the checkpoint is kept for an undo.",
    "stale": "That card was out of date. Read it again before deciding.",
    "elevation_required": "That approval needs an elevated session. Elevate with your passphrase, then try again.",
    "refused": "That could not be done now. The event stream says why.",
    "unavailable": "Repair missions are not available on this host.",
    "invalid_grant": "The grant is not valid; see the event stream.",
}
RECORD_PAGE = 50
RECORD_MAX_PAGE = 100_000 // RECORD_PAGE          # Core refuses an offset past 100,000


def _record_when(at) -> str:
    """A record row's time, local: "13 Nov 14:02"."""
    try:
        return time.strftime("%d %b %H:%M", time.localtime(float(at)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"
_MEMORY_NOTICES = {
    "confirmed": "Kept: the card is confirmed and can now be shown to sessions.",
    "reverified": "Card re-verified.",
    "deprecated": "Set aside: the card is discarded and is never shown to a session.",
    "conflict": "That card is no longer in the state this action needs. Reload and check it.",
    "forbidden": "That card cannot be changed by this action.",
    "not_found": "That card no longer exists.",
    "disabled": "Missions are disabled on this host.",
    "unavailable": "Ship's Memory is unavailable on this host.",
}


CONVERSATION_ID_RE = re.compile(r"[0-9a-f]{16}")
INCIDENT_ID_RE_WEB = re.compile(r"[0-9a-f]{12}")
CONSOLE_TEXT_MAX = 8000


def register_console_pages(app, core) -> None:
    """The Operator Console page and its JSON endpoints. The page is a shell: the thread is drawn by static/console.js from `feed`
    (text only, never HTML). Every mutation is a form-encoded POST with the session CSRF token; the acting operator is always the signed-in
    session's (`g.operator`). Core answers `disabled` while missions are off and `unavailable` while the Console is not enabled."""
    def shell(template, **context):
        ctx = {"health": dashboard_data.summarize_health(), "pipeline_status": dashboard_data.summarize_pipeline_status(core)}
        return render_template(template, ctx=ctx, **context)

    def conversation(conversation_id):
        if CONVERSATION_ID_RE.fullmatch(conversation_id) is None:
            abort(404)
        return conversation_id

    def text_field():
        text = request.form.get("text", "")
        if not text.strip() or len(text) > CONSOLE_TEXT_MAX:
            abort(400)
        return text

    @app.get("/console")
    @app.get("/console/<conversation_id>")
    def console_page(conversation_id=None):
        if conversation_id is not None:
            conversation(conversation_id)
        try:
            status = core("console.status", {})
        except RpcError as error:
            if error.code in ("disabled", "unavailable"):
                return shell("console.html", page="console", state=error.code, status=None, selected=None)
            raise
        # 5.2: NEEDS YOU's "Mount the share root" opens the Console with its request written; the operator reads it and sends.
        # The link names only a container and its folders, each checked; the words are written here, never taken from a link.
        ask = ""
        container = request.args.get("repair", "")
        if container:
            from planet_express.application import known_repairs
            paths = [p for p in request.args.getlist("path") if known_repairs.PATH_RE.fullmatch(p) and ".." not in p]
            if known_repairs.CONTAINER_RE.fullmatch(container):
                ask = known_repairs.fix_the_cause_brief(container, paths[:known_repairs.MAX_PATHS])
        # 5.4.1: the Network tab's "Ask the Console" on a down router, same rule: a checked router name, words written here.
        router = request.args.get("router", "")
        if not ask and dashboard_data.ROUTER_RE.fullmatch(router):
            ask = dashboard_data.router_brief(router)
        return shell("console.html", page="console", state="ready", status=status, selected=conversation_id, ask=ask)

    @app.get("/api/console/list")
    def console_list():
        return jsonify(core("console.list", {}))

    @app.get("/api/console/<conversation_id>/feed")
    def console_feed(conversation_id):
        params = {"conversation_id": conversation(conversation_id)}
        for name in ("after_message", "after_event"):
            value = request.args.get(name)
            if value is not None:
                if re.fullmatch(r"[0-9]{1,15}", value) is None:
                    abort(400)
                params[name] = int(value)
        return jsonify(core("console.feed", params))

    @app.post("/api/console/new")
    def console_new():
        params = {"operator": g.operator, "text": text_field()}
        incident = request.form.get("incident_id", "")
        if incident:
            if INCIDENT_ID_RE_WEB.fullmatch(incident) is None:
                abort(400)
            params["incident_id"] = incident
        return jsonify(core("console.create", params))

    @app.post("/api/console/<conversation_id>/message")
    def console_message(conversation_id):
        return jsonify(core("console.post", {"conversation_id": conversation(conversation_id), "operator": g.operator, "text": text_field()}))

    def action(method):
        def view(conversation_id):
            return jsonify(core(method, {"conversation_id": conversation(conversation_id), "operator": g.operator}))
        return view

    def int_field(name, low=0, high=2**31):
        value = request.form.get(name, "")
        if re.fullmatch(r"[0-9]{1,10}", value) is None or not low <= int(value) <= high:
            abort(400)
        return int(value)

    @app.post("/api/console/<conversation_id>/confirm/prepare")
    def console_confirm_prepare(conversation_id):
        params = {"conversation_id": conversation(conversation_id), "operator": g.operator, "plan_id": int_field("plan_id", 1), "option": int_field("option", 0, 2)}
        if request.form.get("no_backup") == "1":
            params["no_backup"] = True                       # an explicit choice in the sheet; the approval it leads to still needs an elevated session
        return jsonify(core("console.confirm_prepare", params))

    @app.post("/api/console/<conversation_id>/confirm/authorise")
    def console_confirm_authorise(conversation_id):
        grant_hash = request.form.get("grant_hash", "")
        if re.fullmatch(r"[0-9a-f]{64}", grant_hash) is None:
            abort(400)
        elevated = app.elevated_operator() is not None              # true only when THIS request holds a live elevated session
        result = core("console.confirm_authorise", {"conversation_id": conversation(conversation_id), "operator": g.operator,
                                                    "execution_id": int_field("execution_id", 1), "grant_hash": grant_hash, "elevated": elevated})
        if elevated and result.get("used_elevation"):              # slide the window only when an approval that needed elevation was recorded
            app.elevation_acted()
        return jsonify(result)

    @app.post("/api/console/<conversation_id>/confirm/withdraw")
    def console_confirm_withdraw(conversation_id):
        return jsonify(core("console.confirm_withdraw", {"conversation_id": conversation(conversation_id), "operator": g.operator,
                                                          "execution_id": int_field("execution_id", 1)}))

    @app.post("/api/console/<conversation_id>/lesson")
    def console_lesson(conversation_id):
        card_id = request.form.get("card_id", "")
        decision = request.form.get("decision", "")
        if SLUG_RE.fullmatch(card_id) is None or decision not in ("keep", "discard"):
            abort(400)
        params = {"conversation_id": conversation(conversation_id), "operator": g.operator, "card_id": card_id, "decision": decision}
        statement = request.form.get("statement", "")
        if len(statement) > 600:
            abort(400)                                       # never cut the operator's words: refuse, so they shorten it themselves
        if statement:
            params["statement"] = statement
        return jsonify(core("console.lesson", params))

    @app.post("/api/console/<conversation_id>/run/<action>")
    def console_run_action(conversation_id, action):
        if action not in ("rollback", "recheck", "keep"):    # trust mode: pause, resume and take-over are gone; rc14.7 adds check again / keep
            abort(404)
        params = {"conversation_id": conversation(conversation_id), "operator": g.operator, "execution_id": int_field("execution_id", 1), "action": action,
                  "ack_drift": request.form.get("ack_drift") == "1"}
        return jsonify(core("console.execution_action", params))

    app.add_url_rule("/api/console/<conversation_id>/interrupt", "console_interrupt", action("console.interrupt"), methods=["POST"])
    app.add_url_rule("/api/console/<conversation_id>/archive", "console_archive", action("console.archive"), methods=["POST"])
    app.add_url_rule("/api/console/<conversation_id>/plan/scrap", "console_scrap", action("console.scrap_plan"), methods=["POST"])


_UNREAD = object()      # needs_count(): the caller did not read the waiting missions, as opposed to read them and failed


class WaitingMissions(list):
    """The missions waiting on the operator, and whether Core's answer was cut short (`truncated`)."""
    truncated = False


# The mission states that wait on the operator, listed and counted under Missions > NEEDS YOU (rc14.7.4). A legacy
# paused_tripwire mission moves on only by an operator's hand too.
def register_mission_pages(app, core, fleet_cache=None) -> None:
    """The Missions and Memory pages (v4 S4). Server-rendered; every mutation is a form POST that the
    before-request hook has already CSRF-checked and authenticated, and the acting operator is always the
    signed-in session's (`g.operator`), never a form field. Core answers "disabled" while missions are off."""
    from planet_express.memory.models import SLUG_RE

    def shell(template, live=None, **context):
        ctx = {"health": dashboard_data.summarize_health(),
               "pipeline_status": dashboard_data.summarize_pipeline_status(core), **(live or {})}
        if context.get("page") == "missions" and "needs_count" not in context:
            context["needs_count"] = needs_count()         # every Missions page shows the NEEDS YOU count
        return render_template(template, ctx=ctx, **context)

    def notice_for(table):
        return table.get(request.args.get("notice", ""))

    def refuse(error):
        """Map a core refusal to a page-level answer; anything else is core being unavailable."""
        if error.code == "bad_request":
            abort(400)
        if error.code == "not_found":
            abort(404)
        raise error

    def needs_read():
        """Core's NEEDS YOU (4.2: one rule, in Core, `needs.list`), or None when Core cannot answer."""
        try:
            needs = core("needs.list", {})
        except Exception:  # noqa: BLE001 -- a badge or a list is not worth a failed page
            current_app.logger.warning("Could not read NEEDS YOU from core")
            return None
        return needs if isinstance(needs, dict) and isinstance(needs.get("missions"), list) else None

    def waiting_missions(needs=_UNREAD):
        """Missions and Console conversations waiting on the operator, as Core judges them; None when they could not be read."""
        if needs is _UNREAD:
            needs = needs_read()
        if needs is None or not needs.get("missions_readable", True):
            return None
        waiting = WaitingMissions(m for m in needs["missions"] if isinstance(m, dict))
        waiting.truncated = bool(needs.get("truncated"))
        return waiting

    def needs_count(needs=_UNREAD):
        """What NEEDS YOU counts (5.1): Core's decisions (plans waiting, held rollback windows, unknown outcomes, missions and
        conversations waiting on you, memory candidates) plus the faults Overview lists. Unknown is no number, never zero."""
        if needs is _UNREAD:
            needs = needs_read()
        count = needs.get("count") if needs else None
        if not isinstance(count, int):
            return None
        try:
            return count + len(needs_faults(core, fleet_cache))
        except Exception:  # the badge falls back to the decisions; the page itself lists the faults
            current_app.logger.warning("Could not count the faults for NEEDS YOU", exc_info=True)
            return count

    @app.get("/missions")
    def missions_page():
        """The record (4.1, docs/designs/missions-memory.md): everything PE changed or looked into, newest first. Replaces the
        status board. Works with missions off (approved plans, canary updates and safe prunes need no mission tables)."""
        filters = {}
        for name, allowed in (("outcome", RECORD_OUTCOMES), ("nature", RECORD_NATURES), ("origin", RECORD_ORIGINS)):
            value = request.args.get(name) or None
            filters[name] = value if value in allowed else None
        page_raw = request.args.get("page", "1")
        page_no = min(int(page_raw), RECORD_MAX_PAGE) if re.fullmatch(r"[1-9][0-9]{0,5}", page_raw) else 1
        params = {"limit": RECORD_PAGE, "offset": (page_no - 1) * RECORD_PAGE, **{k: v for k, v in filters.items() if v}}
        try:
            record = core("record.list", params)
        except Exception:  # noqa: BLE001 -- an older or unreachable Core: the page says so, it never fails
            current_app.logger.warning("Could not read the record from core")
            record = None
        if not (isinstance(record, dict) and isinstance(record.get("rows"), list) and isinstance(record.get("counts"), dict)):
            record = None                                        # an answer this page cannot read is shown as unreadable
        if record is not None:
            for r in record["rows"]:
                r["when"] = _record_when(r.get("at"))
        usage = None
        if config.MISSIONS_ENABLED:
            try:
                usage = core("mission.provider_usage", {})      # credit and spend as the provider reports them (rc14.7)
            except Exception:  # noqa: BLE001 -- an older Core, or a read that failed: the record still shows
                usage = None

        def rec_url(page=None, **change):
            args = {**filters, **change}
            if page and page > 1:
                args["page"] = page
            return url_for("missions_page", **{k: v for k, v in args.items() if v})

        return shell("missions.html", page="missions", disabled=False, record=record, filters=filters, usage=usage,
                     page_no=page_no, rec_url=rec_url, notice=notice_for(_MISSION_NOTICES), needs_count=needs_count(),
                     crew_voice=dashboard_data.build_record_voice(record, filtered=any(filters.values()),
                                                                outcome=filters.get("outcome")))

    @app.get("/missions/needs-you")
    def needs_you_page():
        """The old dashboard Actions tab (rc14.7.3): plans to authorise, open rollback windows, incidents and hull
        findings. Works with missions off: none of it needs them."""
        # 5.1: the same list as Overview's strip (decisions and faults), in full, and nothing else; then the incident
        # console and hull diagnostics. The past lives in the Record.
        ctx = _overview_context(core, fleet_cache)
        live = {"findings": dashboard_data.summarize_findings(), "bridge": ctx["bridge"],
                "rollback_candidates": ctx["bridge"]["rollback_candidates"], "unknown_steps": ctx["bridge"]["unknown_steps"],
                "waiting_missions": ctx["bridge"]["waiting"]}
        return shell("missions_needs_you.html", page="missions", sub="needs", disabled=False, notice=None,
                     live=live, needs_count=ctx["bridge"]["count"],
                     crew_voice=dashboard_data.build_needs_voice(ctx["bridge"]))

    @app.get("/missions/<mission_id>")
    def mission_page(mission_id):
        if MISSION_ID_RE.fullmatch(mission_id) is None:
            abort(404)
        view = request.args.get("view", "start")
        after = request.args.get("after", "0")
        if (view not in ("start", "latest") or re.fullmatch(r"[0-9]{1,15}", after) is None
                or (view == "latest" and "after" in request.args)):
            abort(400)
        query = ({"mission_id": mission_id, "tail": True, "limit": 100} if view == "latest"
                 else {"mission_id": mission_id, "after_seq": int(after), "limit": 100})
        try:
            mission = core("mission.get", {"mission_id": mission_id})
            events = core("mission.events", query)
        except RpcError as error:
            if error.code == "disabled":
                return shell("mission_detail.html", page="missions", disabled=True, notice=None)
            refuse(error)
        card = None
        # A completed Repair with a checkpoint keeps its card: it can be undone (rolled back) from here (rc14.2).
        if mission["tier"] not in ("observe", "propose") and (mission["status"] in (
                "awaiting_decision", "needs_operator", "recovery_required", "rollback_pending")
                or (mission["status"] == "completed" and mission.get("has_checkpoint"))):
            try:
                card = core("mission.approval_card", {"mission_id": mission_id})
            except RpcError:
                card = None          # an unavailable card hides the controls; it never blocks reading the mission
        return shell("mission_detail.html", page="missions", disabled=False, m=mission, events=events,
                     view=view, closed=mission["status"] in TERMINAL_STATUSES, card=card,
                     # Core says whether the Console decides this run (4.2): only the latest run of an open conversation.
                     in_conversation=bool(mission.get("decided_in_console")),
                     notice=notice_for(_MISSION_NOTICES))

    def mission_action(mission_id, method, extra, done):
        """One operator action on a mission. The operator is `g.operator` (the authenticated dashboard identity); the form
        supplies no identity. `elevated` is True only when THIS request holds a live elevated session."""
        if MISSION_ID_RE.fullmatch(mission_id) is None:
            abort(404)
        elevated = app.elevated_operator() is not None
        try:
            core(method, {"mission_id": mission_id, "operator": g.operator, **extra(elevated)})
            if elevated:
                app.elevation_acted()
            notice = done
        except RpcError as error:
            if error.code == "bad_request":
                abort(400)
            notice = error.code if error.code in ("stale", "elevation_required", "unavailable", "invalid_grant",
                                                  "not_found", "disabled", "in_conversation") else "refused"
        return redirect(url_for("mission_page", mission_id=mission_id, notice=notice))

    @app.post("/missions/<mission_id>/approve")
    def mission_approve(mission_id):
        return mission_action(mission_id, "mission.approve", lambda elevated: {
            "phase": request.form.get("phase", ""), "grant_hash": request.form.get("grant_hash", ""),
            "elevated": elevated}, "approved")

    @app.post("/missions/<mission_id>/deny")
    def mission_deny(mission_id):
        return mission_action(mission_id, "mission.deny",
                              lambda elevated: {"grant_hash": request.form.get("grant_hash", "")}, "denied")

    @app.post("/missions/<mission_id>/rollback")
    def mission_rollback(mission_id):
        return mission_action(mission_id, "mission.rollback",
                              lambda elevated: {"ack_drift": request.form.get("ack_drift") == "1"}, "rolled_back")

    @app.post("/missions/<mission_id>/recheck")
    def mission_recheck(mission_id):
        return mission_action(mission_id, "mission.recheck", lambda elevated: {}, "rechecking")

    @app.post("/missions/<mission_id>/keep")
    def mission_keep(mission_id):
        return mission_action(mission_id, "mission.keep", lambda elevated: {}, "kept")

    @app.post("/missions/<mission_id>/done")
    def mission_done(mission_id):
        """A Console conversation is done (4.0.1, operator): closed as completed, through the Console's own close."""
        if MISSION_ID_RE.fullmatch(mission_id) is None:
            abort(404)
        try:
            owner = core("mission.get", {"mission_id": mission_id}).get("conversation_id")
            if not owner:
                return redirect(url_for("mission_page", mission_id=mission_id, notice="not_conversation"))
            core("console.archive", {"conversation_id": owner, "operator": g.operator})
            notice = "done"
        except RpcError as error:
            if error.code not in ("conflict", "not_found", "disabled", "unavailable", "invalid"):
                refuse(error)
            # 4.2: the Console's own unavailability has its own words (before, the key was shadowed by the Repair one).
            notice = ("console_unavailable" if error.code == "unavailable"
                      else error.code if error.code in _MISSION_NOTICES else "conflict")
        return redirect(url_for("mission_page", mission_id=mission_id, notice=notice))

    @app.post("/missions/<mission_id>/cancel")
    def mission_cancel(mission_id):
        if MISSION_ID_RE.fullmatch(mission_id) is None:
            abort(404)
        try:
            result = core("mission.cancel", {"mission_id": mission_id, "operator": g.operator})
            notice = "cancelled" if result.get("status") == "cancelled" else "cancel_requested"
        except RpcError as error:
            if error.code not in ("conflict", "not_found", "disabled"):
                refuse(error)
            notice = error.code
        return redirect(url_for("mission_page", mission_id=mission_id, notice=notice))

    @app.get("/memory")
    def memory_page():
        try:
            candidates = core("memory.candidates", {"limit": 100})
            confirmed = core("memory.cards", {"status": "confirmed", "limit": 100})
            due = core("memory.review_due", {"limit": 100})
        except RpcError as error:
            if error.code == "disabled":
                return shell("memory.html", page="memory", disabled=True, notice=None)
            if error.code == "unavailable":
                return shell("memory.html", page="memory", disabled=False, unavailable=True,
                             notice=notice_for(_MEMORY_NOTICES),
                             crew_voice=dashboard_data.build_memory_voice(None, None, None, unavailable=True))
            raise
        return shell("memory.html", page="memory", disabled=False, unavailable=False, candidates=candidates,
                     confirmed=confirmed, due=due, notice=notice_for(_MEMORY_NOTICES),
                     crew_voice=dashboard_data.build_memory_voice(candidates, due, confirmed))

    @app.get("/missions/updates")
    def deployments_page():
        """Zoidberg's canary runs, grouped by run (the old History tab, rc14.7.3; under Memory until 4.1: changes to the host
        belong with the record, not with what PE knows). Works with missions off."""
        history = dashboard_data.summarize_update_history()
        return shell("memory_deployments.html", page="missions", sub="updates", disabled=False, notice=None,
                     live={"update_history": history}, needs_count=needs_count(),
                     crew_voice=dashboard_data.build_updates_voice(history))

    @app.get("/memory/deployments")
    def old_deployments_page():
        return redirect(url_for("deployments_page"), 301)

    def card_change(card_id, method, extra, done):
        if SLUG_RE.fullmatch(card_id) is None:
            abort(404)
        try:
            core(method, {"card_id": card_id, "operator": g.operator, **extra})
            notice = done
        except RpcError as error:
            if error.code not in ("conflict", "forbidden", "not_found", "disabled", "unavailable"):
                refuse(error)
            notice = error.code
        return redirect(url_for("memory_page", notice=notice))

    @app.post("/memory/<card_id>/confirm")
    def memory_confirm(card_id):
        return card_change(card_id, "memory.confirm", {}, "confirmed")

    @app.post("/memory/<card_id>/reverify")
    def memory_reverify(card_id):
        return card_change(card_id, "memory.reverify", {}, "reverified")

    @app.post("/memory/<card_id>/deprecate")
    def memory_deprecate(card_id):
        reason = request.form.get("reason", "").strip()
        if len(reason) > 500:
            abort(400)
        return card_change(card_id, "memory.deprecate", {"reason": reason} if reason else {}, "deprecated")


def safe_next(value):
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return "/"
    parsed = urlsplit(value)
    return value if not parsed.scheme and not parsed.netloc else "/"


_HOST_RULE_RE = re.compile(r"Host\(`([^`]+)`\)")
_PATH_RULE_RE = re.compile(r"PathPrefix\(`([^`]+)`\)")


def extract_host(rule: str) -> str:
    """Pull the display host out of a Traefik router rule for the Network tab's
    routing-matrix cards -- purely a presentation shortener over a string that's
    already in ctx, not a new data field. Falls back to the path prefix, then the
    caller passes the router's own service name as the ultimate fallback via the
    template's `or` chain since a rule can combine rules with no Host()/PathPrefix()
    at all (e.g. a pure Method() or Headers() match)."""
    m = _HOST_RULE_RE.search(rule or "")
    if m:
        return m.group(1)
    m = _PATH_RULE_RE.search(rule or "")
    if m:
        return m.group(1)
    return ""


def _extra_host_count(rule: str) -> int:
    return max(len(_HOST_RULE_RE.findall(rule or "")) - 1, 0)


# Why the last read of container routers failed, or None: the warning is logged once per change, not on every page
# load (4.13.1; a stale sharer logged it 175 times in three hours, with no reason given).
_routers_failed: list = [None]


def _routers_failure(exc: Exception | None) -> None:
    """Log a failed read of container routers once per distinct reason, and its recovery once."""
    if exc is None:
        if _routers_failed[0] is not None:
            current_app.logger.info("Container routers read from core again")
        _routers_failed[0] = None
        return
    code = getattr(exc, "code", None) or type(exc).__name__
    detail = getattr(exc, "detail", None) or str(exc)
    reason = f"{code}: {detail}"
    if _routers_failed[0] != reason:
        current_app.logger.warning("Could not read container routers from core (%s); launch links are withheld "
                                   "until it answers", reason)
    _routers_failed[0] = reason


def _launch_links(core, traefik: dict, enforced) -> tuple[dict, dict]:
    """(launch URLs keyed by container, core's router/service owners).

    Derived from the Traefik routers already fetched, each joined to the container that
    declares it -- core reads that from the containers' labels, since this process cannot
    reach Docker -- with config's `links:` folded over the top for the containers whose routes
    cannot be read into a URL honestly. Core down or slow means no derived links, never
    guessed ones.
    """
    owners = {}
    if core is not None and traefik.get("available"):
        try:
            answer = core("containers.routers", {})
            if isinstance(answer, dict) and isinstance(answer.get("routers"), dict) \
                    and isinstance(answer.get("services"), dict):
                owners = answer
                _routers_failure(None)
            else:
                _routers_failure(RpcError("an answer of the wrong shape", "malformed"))
        except Exception as exc:  # noqa: BLE001 -- see above
            _routers_failure(exc)
    urls = casa_scruffy_net.merge_declared_links(
        casa_scruffy_net.container_urls(traefik.get("routers", []), owners,
                                        lan_domain=config.LAN_ONLY_DOMAIN),
        dashboard_data.enforced_value(enforced, "links"),
    )
    return urls, owners


def _widget_containers() -> frozenset:
    """Containers whose image a widget file names -- the drawer's ◉ hint, nothing more."""
    from planet_express.widgets import registry

    try:
        widgets = registry.load_widgets()
    except Exception:  # noqa: BLE001 -- a hint is not worth a 500
        return frozenset()
    return frozenset(name for name, image in dashboard_data.container_images().items()
                     if registry.widgets_matching(image, widgets))


_ICON_CACHE = None


def icon_cache():
    """The icon cache, read-only from this process.

    The dashboard never fills this. It runs as planetexpress-web, which web_access.py grants
    rX on state/ and nothing more, so warming here would fail silently and every container
    would render a monogram. Core warms it when a scan writes the snapshot; this process
    serves what is already on disk.
    """
    global _ICON_CACHE
    if _ICON_CACHE is None:
        from planet_express.core.iconcache import IconCache

        _ICON_CACHE = IconCache(Path(config.STATE_DIR) / "icons")
    return _ICON_CACHE


def _container_icons() -> dict:
    """Container -> icon slug, as the last scan resolved it.

    Read, never derived. Core resolves the slug (honouring a `planetexpress.icon` label),
    fetches the file and records the map; this process serves what is on disk. That is what
    keeps the override working on the container detail page, which renders without an RPC,
    and while Traefik is down, which has nothing to do with what an app's icon is.
    """
    try:
        return icon_cache().read_index()
    except Exception:  # noqa: BLE001 -- an icon is not worth a 500
        current_app.logger.warning("Could not read the resolved icon map")
        return {}


def _remote_routes() -> dict:
    """PE's generated routes (release D), by router name: {host, container, label, hosts}. PE's own record, never the name."""
    if not config.MULTI_HOST.ingress.enabled:
        return {}
    try:
        data = json.loads((Path(config.STATE_DIR) / "remote_routes.json").read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for r in ((data.get("routes") or []) if isinstance(data, dict) else []):
        if isinstance(r, dict) and isinstance(r.get("router"), str) and isinstance(r.get("host"), str):
            out[r["router"]] = {"host": r["host"], "container": r.get("container") or "",
                                "label": r.get("label") or r["router"].rsplit("--", 1)[-1], "hosts": r.get("hosts") or []}
    return out


def _local_container_count() -> int | None:
    monitor = dashboard_data.load_monitor()
    return len(monitor.containers) if monitor and monitor.mode in ("full", "status") else None


def _host_names() -> dict:
    return {e.ssh: e.name for e in config.MULTI_HOST.hosts if e.ssh}


def _fleet_view(fleet_cache):
    if fleet_cache is None:
        return None
    try:
        return fleet_cache.view()
    except Exception:  # noqa: BLE001 -- the host rows are not worth the page
        current_app.logger.warning("Could not read the hosts for NEEDS YOU")
        return None


def _open_incidents(core):
    """The open incidents (Core's cap, 100), or `INCIDENTS_UNREAD` when Core did not answer: never read as none."""
    if core is None:
        return None
    try:
        answer = core("incident.list", {"status": "open", "limit": 100})
    except Exception:  # noqa: BLE001 -- an unread incident list leaves the other faults standing
        current_app.logger.warning("Could not read the open incidents from core")
        return dashboard_data.INCIDENTS_UNREAD
    if isinstance(answer, dict):
        answer = answer.get("incidents")
    return answer if isinstance(answer, list) else dashboard_data.INCIDENTS_UNREAD


def needs_faults(core, fleet_cache) -> list[dict]:
    """The fault half of NEEDS YOU for a page that is not Overview (the Missions badge): the same rule over the same reads,
    without the launch links and AdGuard that only Overview draws."""
    services = dashboard_data.summarize_services()
    tiles = dashboard_data.stack_tiles(services, dashboard_data.summarize_remote_stacks())
    ctx = {"stack_tiles": tiles, "services": services, "traefik": casa_scruffy_net.fetch_traefik_routers()}
    hosts_rows = dashboard_data.summarize_hosts_table(_fleet_view(fleet_cache), tiles, local_read=services["available"])
    return dashboard_data.summarize_faults(ctx, hosts_rows, incidents=_open_incidents(core))


def _bridge(core, fleet_cache, ctx: dict, owners: dict, needs) -> dict:
    """Overview's NEEDS YOU strip, four numbers and host rows (5.1, docs/designs/v5.1-overview-bridge.md). The decisions are
    Core's rule (`needs.list`); the faults are read from what this page already has. Core down leaves the decisions unknown
    (no number, never zero) and the faults standing."""
    hosts_rows = dashboard_data.summarize_hosts_table(_fleet_view(fleet_cache), ctx.get("stack_tiles") or [],
                                                      local_read=bool((ctx.get("services") or {}).get("available")))
    incidents = _open_incidents(core)
    rollback = None
    unknown: list | None = None
    if core is not None:
        try:
            rollback = core("canary.candidates", {})
        except Exception:  # noqa: BLE001 -- Core's database holds the windows; this process may not read it
            current_app.logger.warning("Could not read the canary rollback windows from core")
        try:
            unknown = core("execution.unknown_remote", {})
        except Exception:  # noqa: BLE001 -- None says "could not read", never "none"
            current_app.logger.warning("Could not read the unknown outcomes on other hosts from core")
    faults = dashboard_data.summarize_faults(ctx, hosts_rows, incidents=incidents, owners=owners,
                                             repairs=needs.get("repairs") if isinstance(needs, dict) else None)
    decisions = needs.get("count") if isinstance(needs, dict) and isinstance(needs.get("count"), int) else None
    waiting = None
    if isinstance(needs, dict) and isinstance(needs.get("missions"), list) and needs.get("missions_readable", True):
        waiting = WaitingMissions(m for m in needs["missions"] if isinstance(m, dict))
        waiting.truncated = bool(needs.get("truncated"))
    memory = needs.get("memory_candidates") if isinstance(needs, dict) else None
    return {
        "hosts": hosts_rows or [], "faults": faults, "decisions": decisions, "waiting": waiting,
        "plans": needs.get("plans") if isinstance(needs, dict) else None,
        "memory_candidates": memory if isinstance(memory, int) else 0,
        "repairs": needs.get("repairs", []) if isinstance(needs, dict) else [],
        "rollback_candidates": rollback or [], "unknown_steps": unknown,
        "count": None if decisions is None else decisions + len(faults),
        # Unknown decisions are never "all clear": at least warn.
        "level": "crit" if any(f["level"] == "crit" for f in faults) else "warn" if faults or decisions != 0 else "ok",
        "numbers": dashboard_data.summarize_bridge_numbers(ctx, hosts_rows, ctx.get("overview_tiles") or {}),
    }


def index(core=None, fleet_cache=None):
    ctx = _overview_context(core, fleet_cache)
    ctx["telegram_bot_username"] = config.telegram_bot_username()
    ctx["professor_lines"] = dashboard_data.build_professor_lines(ctx)
    ctx["crew_voices"] = dashboard_data.build_dashboard_voices(ctx)
    return render_template("dashboard.html", ctx=ctx)


def _overview_context(core=None, fleet_cache=None):
    # Live network pollers merged in separately from build_dashboard_context()'s
    # file-based state -- keeps the file-vs-live-HTTP boundary explicit here, in the
    # one route allowed to do this kind of I/O, rather than folding it into
    # dashboard_data.py's zero-I/O contract.
    # The editable config values this page shows, as core enforces them. Activation re-execs
    # core only, and this process's reload watcher follows the file, so its own import can be
    # behind OR ahead of core. Without core's answer the page falls back: pause decisions to
    # the scan's own, backup jobs and links to this process's import.
    enforced = None
    if core is not None:
        try:
            enforced = dashboard_data.parse_enforced(core("config.enforced", {}))
        except Exception:
            current_app.logger.warning("Could not read enforced config from core", exc_info=True)
        else:
            refused = {"paused_containers", "backup_jobs", "links"} - set(enforced)
            if refused:
                current_app.logger.warning(
                    "Core's enforced config had unusable %s; falling back (pause decisions to the "
                    "scan's own, the rest to this process's config)",
                    ", ".join(sorted(refused)))
    ctx = dashboard_data.build_dashboard_context(enforced, core=core)       # the pipeline from Core's own view (rc14.7.9)
    needs = None
    if core is not None:
        # The open canary rollback windows are read on Missions > NEEDS YOU now (rc14.7.3), not here.
        try:
            # The Hull tile's PLANS count. RunStatus.pending_plan_id was the shell planner's
            # signal and nothing writes it any more, so reading it would have reported "0 plans"
            # with approvals genuinely waiting. Same source as /api/approvals.
            # The HULL tile counts what NEEDS YOU counts (4.2): one rule, in Core. Unknown stays unknown.
            needs = core("needs.list", {})
            if isinstance(needs, dict) and isinstance(needs.get("count"), int):
                ctx["pending_approvals"] = needs["count"]
            elif isinstance(needs, dict) and isinstance(needs.get("plans"), int):
                ctx["pending_approvals"] = needs["plans"]   # the windows could not be read: the plans waiting still show (review)
        except Exception:  # noqa: BLE001 -- core being down empties one count, it never 500s the page
            current_app.logger.warning("Could not read pending approvals from core")
    ctx["traefik"] = casa_scruffy_net.fetch_traefik_routers()
    # Zone grouping, LAN-twin merging and provider tagging are string work over the router
    # rules. Doing it in Jinja would mean regexing Host() out of a rule in a template.
    ctx["router_zones"] = casa_scruffy_net.group_routers(ctx["traefik"]["routers"])
    ctx["launch_urls"], owners = _launch_links(core, ctx["traefik"], enforced)
    dashboard_data.attach_launch_links(ctx["services"], ctx["launch_urls"],
                                       _widget_containers(),
                                       _container_icons())
    # A DOWN pill links to the container's detail view, when core can say which container
    # declares that router and the scan which stack/service that container is.
    by_container = {member["container"]: (stack["name"], member["service"])
                    for stack in ctx["services"].get("stacks", [])
                    for member in stack.get("members", []) if member.get("container")}

    def detail_for(raw):
        short, _, provider = raw.partition("@")
        container = (owners.get("routers") or {}).get(short) if provider == "docker" else None
        target = by_container.get(container)
        return url_for("container_detail", stack=target[0], service=target[1]) if target else None
    container_icons = _container_icons()
    remote = _remote_routes()

    def icon_for(raw):
        short, _, provider = raw.partition("@")
        if provider == "file" and short in remote:                  # a route PE wrote for another host's container
            return container_icons.get(f'{remote[short]["host"]}/{remote[short]["container"]}')
        container = (owners.get("routers") or {}).get(short) if provider == "docker" else None
        return container_icons.get(container) if container else None

    casa_scruffy_net.link_pills(ctx["router_zones"], ctx["traefik"]["routers"],
                                lan_domain=config.LAN_ONLY_DOMAIN, detail_for=detail_for,
                                icon_for=icon_for)
    casa_scruffy_net.name_remote_pills(ctx["router_zones"], remote, _host_names(), hosts_href=url_for("index") + "#drawer=host:{host}")
    ctx["adguard"] = casa_scruffy_net.fetch_adguard_stats()
    ctx["adguard_stats"] = dashboard_data.summarize_adguard(ctx["adguard"])
    ctx["overview_tiles"] = dashboard_data.summarize_overview_tiles(
        ctx, ctx["traefik"], ctx["adguard"]
    )
    ctx["bridge"] = _bridge(core, fleet_cache, ctx, owners, needs)
    ctx["down_routers"] = dashboard_data.summarize_down_routers(
        ctx["traefik"],
        owners,
        ctx.get("stack_tiles"),
        remote=remote,
        host_names=_host_names(),
        detail_for=detail_for,
        console_enabled=bool(config.MISSIONS_ENABLED and config.MISSIONS.console.enabled),
    )
    return ctx


def widget():
    return jsonify(dashboard_data.summarize_health())


def hosts(fleet_cache, core=None):
    """5.1: the Hosts tab folded into Overview (a row per host, each opening its drawer). Old links land there."""
    return redirect(url_for("index"))


def main() -> None:
    # Falls back to the default on an empty/invalid value, not just a missing one --
    # a systemd unit rendered without a real port (e.g. DASHBOARD_PORT substituted as
    # "") would otherwise set CASA_DASHBOARD_PORT="" and crash int("") at startup.
    try:
        port = int(os.environ.get("CASA_DASHBOARD_PORT", "8420") or "8420")
    except ValueError:
        port = 8420
    # debug=False is a deliberate, explicit choice, not Flask's implicit default --
    # Werkzeug's interactive debugger is a known RCE vector once reachable off
    # localhost, and this process binds 0.0.0.0.
    try:
        app = create_app()
    except (NotACheckout, DashboardConfigError) as exc:
        sys.exit(str(exc))                      # one line, not a traceback (4.10)
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
