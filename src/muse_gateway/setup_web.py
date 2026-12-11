"""Setup wizard on the loopback admin listener (``/setup``), for the first configuration after install.

Security model:
- reachable only on the admin listener (127.0.0.1), never through the public listener or the proxy;
- requests carrying proxy headers (Forwarded, X-Forwarded-*, X-Real-IP) are refused, and the Host header
  must name a loopback address (an SSH tunnel keeps it so);
- sign-in with a one-time setup token printed by the installer (only its SHA-256 is stored), then a
  short in-memory session cookie (HttpOnly, SameSite=Strict, Path=/setup);
- every POST needs the session CSRF token and, when the browser sends one, a matching Origin;
- strict CSP (no inline script or style), no caching, no framing;
- once closed, every /setup URL answers 404 until ``muse-gateway-admin setup --reopen``.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import os
import re
import shutil
from importlib import resources
from pathlib import Path

from aiohttp import web

from . import __version__, experimental_login, logs, pairing_tools, setup_state
from .app import K_CFG, K_MUSE, K_STORE, create_chat, log
from .experimental_endpoints import Endpoints
from .muse import MuseError
from .queue import Busy

COOKIE = "mgw_setup"
K_SESSIONS = web.AppKey("setup_sessions", setup_state.Sessions)
R_SESSION = web.RequestKey("setup_session", setup_state.Session)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")
CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; connect-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
STEPS = (
    ("preflight", "Preflight"),
    ("sdk-token", "SDK token"),
    ("mode", "Sign-in mode"),
    ("pairing", "Pairing"),
    ("verify", "Verify link"),
    ("api-token", "First API token"),
    ("finish", "Finish"),
)
SDK_TERMS = experimental_login.TERMS_SDK
EU_TERMS = experimental_login.TERMS_EU_UK
_HOST_RE = re.compile(r"^(\[::1\]|[a-z0-9.\-]+)(:\d{1,5})?$")


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


# ----------------------------------------------------------------------------- guard
def _secure(resp: web.StreamResponse) -> web.StreamResponse:
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _plain(status: int, text: str) -> web.Response:
    return web.Response(status=status, text=text + "\n", content_type="text/plain")


def host_ok(request: web.Request) -> bool:
    host = request.headers.get("Host", "").strip().lower()
    m = _HOST_RE.match(host)
    return m is not None and m.group(1) in LOOPBACK_HOSTS


async def guard(request: web.Request, handler) -> web.StreamResponse:
    """Called by the admin middleware for /setup paths (loopback peer already checked)."""
    cfg = request.app[K_CFG]
    if not setup_state.is_open(cfg.setup_file):
        return _plain(404, "Not Found")
    if any(h in request.headers for h in PROXY_HEADERS):
        return _secure(_plain(403, "The setup page is local only: open it through an SSH tunnel, not a proxy."))
    if not host_ok(request):
        return _secure(_plain(421, "Use http://localhost:<port>/setup (loopback host only)."))
    if request.path.startswith("/setup/static/"):
        return _secure(await handler(request))
    sessions = request.app[K_SESSIONS]
    session = sessions.get(request.cookies.get(COOKIE), setup_state.generation(cfg.setup_file))
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"http://{request.headers.get('Host', '')}":
            return _secure(_plain(403, "Cross-origin request refused."))
    if request.path in ("/setup", "/setup/") and request.method == "GET" and session is None:
        return _secure(page_login(request))
    if request.path == "/setup/login":
        return _secure(await handler(request))
    if session is None:
        if request.method == "GET" and not request.path.startswith("/setup/api/"):
            raise web.HTTPSeeOther("/setup")
        return _secure(_plain(401, "Session expired: sign in again."))
    if request.method == "POST":
        form = await request.post()
        given = str(form.get("csrf", ""))
        if not given or not hmac.compare_digest(given.encode(), session.csrf.encode()):
            return _secure(_plain(403, "Invalid form token: reload the page and try again."))
    request[R_SESSION] = session
    return _secure(await handler(request))


# ----------------------------------------------------------------------------- rendering
def _layout(title: str, body: str, *, step: str = "", session: setup_state.Session | None = None) -> web.Response:
    nav = ""
    if session is not None:
        done = session.data.setdefault("done_steps", set())
        items = []
        for i, (key, label) in enumerate(STEPS, 1):
            cls = "current" if key == step else ("done" if key in done else "")
            state = "current" if key == step else ("done" if key in done else "")
            items.append(
                f'<li class="{cls}"><a href="/setup/{key}"><span class="n">{i}</span>{esc(label)}'
                f'<span class="state">{state}</span></a></li>'
            )
        nav = (
            '<nav class="steps" aria-label="Setup steps"><ol>' + "".join(items) + "</ol>"
            f'<form method="post" action="/setup/logout" class="logout">{_csrf(session)}'
            '<button class="link" type="submit">Sign out</button></form></nav>'
        )
    flash = ""
    if session is not None and session.data.get("flash"):
        kind, text = session.data.pop("flash")
        flash = f'<div class="notice {esc(kind)}" role="status">{esc(text)}</div>'
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="same-origin">
<title>{esc(title)} - Muse Gateway setup</title>
<link rel="stylesheet" href="/setup/static/setup.css">
<script src="/setup/static/setup.js" defer></script>
</head><body>
<header class="top"><div class="brand">Muse Gateway <span>setup</span></div><div class="ver">v{esc(__version__)} &middot; local only</div></header>
<div class="shell{" with-nav" if nav else ""}">{nav}<main><h1>{esc(title)}</h1>{flash}{body}</main></div>
</body></html>"""
    return web.Response(text=page, content_type="text/html")


def _csrf(session: setup_state.Session) -> str:
    return f'<input type="hidden" name="csrf" value="{esc(session.csrf)}">'


def _flash(request: web.Request, kind: str, text: str) -> None:
    request[R_SESSION].data["flash"] = (kind, text)


def _mark(request: web.Request, step: str) -> None:
    request[R_SESSION].data.setdefault("done_steps", set()).add(step)


def _rows(rows: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<tr><th scope="row">{esc(k)}</th><td><span class="tag {esc(cls)}">{esc(v)}</span></td></tr>'
        if cls
        else f'<tr><th scope="row">{esc(k)}</th><td>{esc(v)}</td></tr>'
        for k, v, cls in rows
    )
    return f'<table class="kv">{body}</table>'


def page_login(request: web.Request, error: str = "") -> web.Response:
    err = f'<div class="notice error" role="alert">{esc(error)}</div>' if error else ""
    body = f"""{err}
<p class="lead">Enter the one-time setup token printed by the installer.
If you no longer have it, run <code>sudo muse-gateway-admin setup</code> on the server to issue a new one.</p>
<form method="post" action="/setup/login" class="card narrow" autocomplete="off">
<label for="token">Setup token</label>
<input id="token" name="token" type="password" required spellcheck="false" autocomplete="one-time-code">
<button type="submit">Sign in</button>
</form>
<p class="muted">The token works once and expires after 24 hours. Sessions last 15 minutes.</p>"""
    resp = _layout("Sign in", body)
    if error:
        resp.set_status(401)
    return resp


# ----------------------------------------------------------------------------- auth
async def login(request: web.Request) -> web.StreamResponse:
    sessions = request.app[K_SESSIONS]
    cfg = request.app[K_CFG]
    if sessions.locked():
        return _plain(429, "Too many failed attempts: wait five minutes.")
    form = await request.post()
    gen = setup_state.consume_token(cfg.setup_file, str(form.get("token", "")))
    if gen is None:
        sessions.note_failure()
        logs.event(log, "setup sign-in refused")
        return page_login(request, "That token is not valid, already used or expired.")
    session = sessions.create(gen)
    pairing_tools.audit(cfg.audit_file, "setup_sign_in", outcome="ok")
    resp = web.HTTPSeeOther("/setup/preflight")
    resp.set_cookie(COOKIE, session.sid, max_age=int(sessions.ttl), path="/setup", httponly=True, samesite="Strict")
    raise resp


async def logout(request: web.Request) -> web.StreamResponse:
    request[R_SESSION].data.clear()
    request.app[K_SESSIONS]._items.pop(request[R_SESSION].sid, None)
    resp = web.HTTPSeeOther("/setup")
    resp.del_cookie(COOKIE, path="/setup")
    raise resp


async def index(request: web.Request) -> web.StreamResponse:
    raise web.HTTPSeeOther("/setup/preflight")


# ----------------------------------------------------------------------------- steps
def _pstatus(request: web.Request) -> dict:
    return pairing_tools.status(request.app[K_CFG].muse_state_dir)


async def preflight(request: web.Request) -> web.Response:
    cfg = request.app[K_CFG]
    st = _pstatus(request)
    try:
        import musegadget  # noqa: F401

        sdk = ("installed", "ok")
    except ImportError:
        sdk = ("missing", "bad")
    data_ok = os.access(cfg.data_dir, os.W_OK)
    rows = [
        ("Muse Gadget SDK", *sdk),
        (
            "ffmpeg (voice and audio)",
            "found" if shutil.which("ffmpeg") else "missing",
            "ok" if shutil.which("ffmpeg") else "bad",
        ),
        ("Gateway data directory", "writable" if data_ok else "not writable", "ok" if data_ok else "bad"),
        ("Muse state directory", st["state_dir"], ""),
        ("State directory access", _access_label(st), "ok" if st["readable"] else "bad"),
        ("Pairing", "paired" if st.get("paired") else "not paired", "ok" if st.get("paired") else "warn"),
        ("Public API listener", f"{cfg.host}:{cfg.port}", "ok" if cfg.host in ("127.0.0.1", "::1") else "warn"),
        ("Admin listener", f"127.0.0.1:{cfg.admin_port} (loopback)", "ok"),
        (
            "Experimental sign-in",
            "enabled in config" if cfg.experimental_login else "disabled (default)",
            "warn" if cfg.experimental_login else "ok",
        ),
    ]
    _mark(request, "preflight")
    note = ""
    if st.get("paired"):
        note = (
            '<div class="notice ok">This host is already configured: a valid pairing is present. '
            "You can check the link, create an API token and close the setup. Nothing in the pairing will be changed.</div>"
        )
    body = f"""{note}<p class="lead">Checks on this host. Problems marked <span class="tag bad">missing</span> must be fixed before going on.</p>
{_rows(rows)}<div class="actions"><a class="button" href="/setup/sdk-token">Continue</a></div>"""
    return _layout("Preflight", body, step="preflight", session=request[R_SESSION])


def _age(hours: object) -> str:
    if not isinstance(hours, (int, float)):
        return "unknown"
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return f"{int(hours)} hours ago"
    return f"{int(hours // 24)} days ago"


def _access_label(st: dict) -> str:
    if not st["readable"]:
        return "not readable by the gateway"
    return "read and write" if st["writable"] else "read only (changes go through the admin CLI)"


async def sdk_token_page(request: web.Request) -> web.Response:
    st = _pstatus(request)
    session = request[R_SESSION]
    have = st.get("sdk_token") not in (None, "none") or st.get("sdk_token_env")
    if have:
        _mark(request, "sdk-token")
        state = f'<div class="notice ok">An SDK token is configured ({esc(st.get("sdk_token") if st.get("sdk_token") != "none" else "from the environment")}).</div>'
    else:
        state = '<div class="notice warn">No SDK token found on this host.</div>'
    if st["writable"]:
        form = f"""<form method="post" action="/setup/sdk-token" class="card" autocomplete="off">{_csrf(session)}
<label for="sdk">SDK token</label>
<input id="sdk" name="sdk_token" type="password" required spellcheck="false" placeholder="mgst_...">
<label class="check"><input type="checkbox" name="terms" value="1" required>
I have read and accept the <a href="{SDK_TERMS}" target="_blank" rel="noopener noreferrer">Muse Gadget SDK token terms</a>
(personal, non-commercial use on my own account).</label>
<button type="submit">{"Replace token" if have else "Save token"}</button></form>"""
    else:
        form = f"""<div class="card"><p>The gateway cannot write the Muse state directory from here (service sandbox).
Save the token on the server instead; it is read from standard input and never echoed:</p>
<pre>sudo muse-gateway-admin set-sdk-token</pre>
<p class="muted">By saving it you accept the <a href="{SDK_TERMS}" target="_blank" rel="noopener noreferrer">SDK token terms</a>.</p></div>"""
    body = f"""<p class="lead">The SDK token comes from <a href="https://gadgets.muse.ai" target="_blank" rel="noopener noreferrer">gadgets.muse.ai</a>
and lets this device pair with your Muse account.</p>{state}{form}
<div class="actions"><a class="button secondary" href="/setup/preflight">Back</a><a class="button" href="/setup/mode">Continue</a></div>"""
    return _layout("SDK token", body, step="sdk-token", session=session)


async def sdk_token_save(request: web.Request) -> web.StreamResponse:
    cfg = request.app[K_CFG]
    form = await request.post()
    if form.get("terms") != "1":
        _flash(request, "error", "Accept the SDK token terms to continue.")
        raise web.HTTPSeeOther("/setup/sdk-token")
    try:
        token = pairing_tools.parse(str(form.get("sdk_token", "")), "sdk_token")
        assert isinstance(token, str)
        pairing_tools.install(cfg.muse_state_dir, cfg.backups_dir, sdk_token=token)
    except (pairing_tools.PairingError, OSError) as exc:
        _flash(
            request, "error", str(exc) if isinstance(exc, pairing_tools.PairingError) else "Could not save the token."
        )
        raise web.HTTPSeeOther("/setup/sdk-token") from None
    pairing_tools.audit(cfg.audit_file, "sdk_token_saved", terms_accepted=True)
    _flash(request, "ok", "SDK token saved.")
    raise web.HTTPSeeOther("/setup/mode")


async def mode_page(request: web.Request) -> web.Response:
    cfg = request.app[K_CFG]
    session = request[R_SESSION]
    current = session.data.get("mode", "official")
    exp_state = (
        "Enabled in the configuration. A risk confirmation is still required."
        if cfg.experimental_login
        else "Disabled. To enable it, set <code>MGW_EXPERIMENTAL_LOGIN=1</code> in the gateway configuration and restart the service."
    )
    disabled = "" if cfg.experimental_login else " disabled"
    body = f"""<p class="lead">Choose how this gateway signs in to Muse.</p>
<form method="post" action="/setup/mode" class="choices">{_csrf(session)}
<label class="choice"><input type="radio" name="mode" value="official"{" checked" if current == "official" else ""}>
<span><strong>Official pairing (recommended)</strong>
Pair with the Muse app over Bluetooth through the Muse Gadget SDK, or import the pairing files of a device
paired on another machine. Supported by the SDK and its terms.</span></label>
<label class="choice{" off" if disabled else ""}"><input type="radio" name="mode" value="experimental"{" checked" if current == "experimental" else ""}{disabled}>
<span><strong>Experimental phone-less sign-in</strong>
Email or phone number plus a one-time code, using unofficial, undocumented endpoints. May breach the
<a href="{EU_TERMS}" target="_blank" rel="noopener noreferrer">Muse EU/UK Supplemental Terms</a> and the
<a href="{SDK_TERMS}" target="_blank" rel="noopener noreferrer">SDK token terms</a>; the account may be suspended. {exp_state}</span></label>
<div class="actions"><a class="button secondary" href="/setup/sdk-token">Back</a><button type="submit">Continue</button></div></form>"""
    return _layout("Sign-in mode", body, step="mode", session=session)


async def mode_save(request: web.Request) -> web.StreamResponse:
    form = await request.post()
    mode = str(form.get("mode", "official"))
    if mode == "experimental" and not request.app[K_CFG].experimental_login:
        _flash(request, "error", "Experimental sign-in is disabled in the configuration.")
        raise web.HTTPSeeOther("/setup/mode")
    request[R_SESSION].data["mode"] = "experimental" if mode == "experimental" else "official"
    _mark(request, "mode")
    raise web.HTTPSeeOther("/setup/experimental" if mode == "experimental" else "/setup/pairing")


async def pairing_page(request: web.Request) -> web.Response:
    session = request[R_SESSION]
    st = _pstatus(request)
    if st.get("paired"):
        _mark(request, "pairing")
        body = f"""<div class="notice ok">Already paired. The existing pairing is kept as it is.</div>
{_rows([("Gadget node id", st.get("node_id") or "unknown", ""), ("Device token saved", _age(st.get("token_age_hours")), ""), ("State directory", st["state_dir"], "")])}
<p class="muted">To replace it, use <code>sudo muse-gateway-admin import-pairing FILE --force</code> on the server (a backup is kept), or remove the device from the Muse app and pair again.</p>
<div class="actions"><a class="button secondary" href="/setup/mode">Back</a><a class="button" href="/setup/verify">Continue</a></div>"""
        return _layout("Pairing", body, step="pairing", session=session)
    ble = ""
    node = st.get("node_id")
    if node:
        ble = f" The device appears as <code>MuseGadget{esc(node[-6:].upper())}</code>."
    if st["writable"]:
        upload = f"""<form method="post" action="/setup/import" enctype="multipart/form-data" class="card">{_csrf(session)}
<label for="p">pairing.json</label><input id="p" name="pairing" type="file" accept=".json,application/json" required>
<label for="i">identity.json (optional, recommended)</label><input id="i" name="identity" type="file" accept=".json,application/json">
<p class="muted">The files are validated and checked live with Muse before anything is written. Mode 0600.</p>
<button type="submit">Import and verify</button></form>"""
    else:
        upload = """<div class="card"><p>The service cannot write the Muse state directory. Copy the files to the server and run:</p>
<pre>sudo muse-gateway-admin import-pairing pairing.json --identity identity.json</pre></div>"""
    body = f"""<div class="notice warn" data-poll="/setup/api/status">Waiting for a pairing. This page updates by itself.</div>
<h2>Pair with the Muse app</h2>
<ol class="plain">
<li>Save the SDK token (step 2) and turn Bluetooth on.</li>
<li>On this host run <code>sudo musegadget pair</code>: it opens Bluetooth setup for a few minutes.</li>
<li>In the Muse app, add a gadget and pick this device.{ble}</li>
</ol>
<h2>Or import files from another machine</h2>
<p>Headless hosts can be paired on another Linux machine with the same SDK, then the files copied here
(<code>pairing.json</code>, <code>identity.json</code>, and the SDK token).</p>{upload}
<div class="actions"><a class="button secondary" href="/setup/mode">Back</a><a class="button" href="/setup/verify">Continue</a></div>"""
    return _layout("Pairing", body, step="pairing", session=session)


async def import_files(request: web.Request) -> web.StreamResponse:
    cfg = request.app[K_CFG]
    form = await request.post()

    def text(name: str) -> str | None:
        f = form.get(name)
        if f is None or not hasattr(f, "file"):
            return None
        raw = f.file.read(pairing_tools.MAX_FILE_BYTES + 1)
        if len(raw) > pairing_tools.MAX_FILE_BYTES:
            raise pairing_tools.PairingError(f"{name} is too large")
        return raw.decode("utf-8", "replace") if raw else None

    try:
        p_raw, i_raw = text("pairing"), text("identity")
        if not p_raw:
            raise pairing_tools.PairingError("choose a pairing.json file")
        pairing = pairing_tools.parse(p_raw, "pairing")
        ident = pairing_tools.parse(i_raw, "identity") if i_raw else None
        assert isinstance(pairing, dict) and (ident is None or isinstance(ident, dict))
        res = await asyncio.to_thread(
            pairing_tools.import_pairing,
            cfg.muse_state_dir,
            cfg.backups_dir,
            pairing=pairing,
            identity=ident,
            fetch=request.app.get(K_FETCH),  # type: ignore[arg-type]
        )
    except (pairing_tools.PairingError, OSError) as exc:
        msg = str(exc) if isinstance(exc, pairing_tools.PairingError) else "Could not write the pairing files."
        pairing_tools.audit(cfg.audit_file, "pairing_import", source="wizard", outcome="failed", reason=msg[:120])
        _flash(request, "error", msg)
        raise web.HTTPSeeOther("/setup/pairing") from None
    pairing_tools.audit(cfg.audit_file, "pairing_import", source="wizard", outcome="ok", vms=res["vms"])
    _flash(request, "ok", f"Pairing imported and verified ({res['vms']} Muse VM).")
    raise web.HTTPSeeOther("/setup/verify")


async def api_status(request: web.Request) -> web.Response:
    st = _pstatus(request)
    return web.json_response({"paired": bool(st.get("paired")), "node_id": st.get("node_id")})


async def verify_page(request: web.Request) -> web.Response:
    session = request[R_SESSION]
    result = session.data.pop("verify_result", None)
    out = ""
    if result:
        out = _rows(result)
    body = f"""<p class="lead">Connects to your Muse VM with the current pairing and runs a harmless lookup.
It does not write to any chat.</p>{out}
<form method="post" action="/setup/verify" class="inline">{_csrf(session)}<button type="submit">Run check</button></form>
<div class="actions"><a class="button secondary" href="/setup/pairing">Back</a><a class="button" href="/setup/api-token">Continue</a></div>"""
    return _layout("Verify link", body, step="verify", session=session)


async def verify_run(request: web.Request) -> web.StreamResponse:
    muse = request.app[K_MUSE]
    st = _pstatus(request)
    if not st.get("paired"):
        request[R_SESSION].data["verify_result"] = [("Pairing", "not paired", "bad")]
        raise web.HTTPSeeOther("/setup/verify")
    ok = await muse.probe()
    h = await muse.health()
    rows = [
        ("Pairing", "present", "ok"),
        ("Link to Muse", "up" if ok else "down", "ok" if ok else "bad"),
    ]
    if not ok and h.get("last_error"):
        rows.append(("Last error", str(h["last_error"]), "warn"))
    if ok:
        _mark(request, "verify")
    request[R_SESSION].data["verify_result"] = rows
    raise web.HTTPSeeOther("/setup/verify")


async def api_token_page(request: web.Request) -> web.Response:
    session = request[R_SESSION]
    store = request.app[K_STORE]
    active = sum(1 for t in store.list() if t.active)
    new = session.data.pop("new_token", None)
    if new:
        token, info = new
        shown = f"""<div class="notice ok">Token created. It is shown only now: copy it to a password manager.</div>
<div class="secret"><code id="new-token">{esc(token)}</code><button type="button" class="secondary" data-copy="new-token">Copy</button></div>
{_rows([("Token id", info["id"], ""), ("Name", info["name"], ""), ("Side chat", "created", "ok")])}"""
    else:
        shown = ""
    plural = "token is" if active == 1 else "tokens are"
    existing = f'<p class="muted">{active} active {plural} already configured on this gateway.</p>' if active else ""
    body = f"""{shown}<p class="lead">Each API token gets its own new Muse side chat. Your main chat is never used.</p>{existing}
<form method="post" action="/setup/api-token" class="card" autocomplete="off">{_csrf(session)}
<label for="name">Token name</label><input id="name" name="name" required maxlength="64" placeholder="my-service">
<label for="instr">Instructions for the side chat (optional)</label>
<textarea id="instr" name="instructions" rows="3" maxlength="2000"></textarea>
<button type="submit" data-busy="Creating the side chat...">Create token</button></form>
<div class="actions"><a class="button secondary" href="/setup/verify">Back</a><a class="button" href="/setup/finish">Continue</a></div>"""
    return _layout("First API token", body, step="api-token", session=session)


async def api_token_create(request: web.Request) -> web.StreamResponse:
    form = await request.post()
    store = request.app[K_STORE]
    try:
        token, row = store.create_token(str(form.get("name") or ""), None)
    except ValueError as exc:
        _flash(request, "error", str(exc))
        raise web.HTTPSeeOther("/setup/api-token") from None
    try:
        await create_chat(request.app, row, str(form.get("instructions") or ""))
    except (MuseError, Busy) as exc:
        store.revoke(row.id)
        _flash(request, "error", f"The side chat was not created ({exc}); token {row.id} was revoked.")
        raise web.HTTPSeeOther("/setup/api-token") from None
    logs.event(log, "token created", token=row.id, name=row.name, via="setup")
    request[R_SESSION].data["new_token"] = (token, row.public())
    _mark(request, "api-token")
    raise web.HTTPSeeOther("/setup/api-token")


async def finish_page(request: web.Request) -> web.Response:
    session = request[R_SESSION]
    st = _pstatus(request)
    warn = (
        ""
        if st.get("paired")
        else '<div class="notice warn">The host is not paired yet: the API will answer 503 until it is.</div>'
    )
    body = f"""{warn}<p class="lead">Closing the setup disables this page: every <code>/setup</code> address will answer 404.
It can be reopened on the server with <code>sudo muse-gateway-admin setup --reopen</code>.</p>
<form method="post" action="/setup/finish" class="card narrow">{_csrf(session)}
<button type="submit" data-confirm="Close the setup now?">Close setup</button></form>
<div class="actions"><a class="button secondary" href="/setup/api-token">Back</a></div>"""
    return _layout("Finish", body, step="finish", session=session)


async def finish_close(request: web.Request) -> web.StreamResponse:
    cfg = request.app[K_CFG]
    setup_state.close(cfg.setup_file, "wizard")
    request.app[K_SESSIONS].drop_all()
    pairing_tools.audit(cfg.audit_file, "setup_closed", source="wizard")
    logs.event(log, "setup closed", via="wizard")
    page = _layout(
        "Setup closed",
        '<div class="notice ok">The setup is closed. This page is no longer available.</div>'
        "<p>Manage tokens with <code>sudo muse-gateway-admin</code> on the server.</p>",
    )
    page.del_cookie(COOKIE, path="/setup")
    return page


# ----------------------------------------------------------------------------- experimental
def _exp_flow(request: web.Request) -> experimental_login.ExperimentalLogin | None:
    flow = request[R_SESSION].data.get("exp")
    if flow is not None and flow.expired:
        flow.wipe()
        request[R_SESSION].data.pop("exp", None)
        return None
    return flow


def _exp_enabled(request: web.Request) -> None:
    if not request.app[K_CFG].experimental_login:
        raise web.HTTPNotFound(text="Not Found\n")


async def exp_page(request: web.Request) -> web.Response:
    _exp_enabled(request)
    session = request[R_SESSION]
    st = _pstatus(request)
    risk = f"""<div class="notice error risk"><strong>Experimental and unofficial.</strong>
This sign-in uses internal Muse/Meta endpoints that are not part of the Muse Gadget SDK. It may breach the
<a href="{EU_TERMS}" target="_blank" rel="noopener noreferrer">Muse Supplemental Terms for the EU/UK</a>
(which forbid reverse engineering and bypassing access controls) and the
<a href="{SDK_TERMS}" target="_blank" rel="noopener noreferrer">SDK token terms</a>.
Your account may be limited or suspended, and the flow may stop working at any time. Use it only with your own
account and at your own risk. The official pairing is the supported path.</div>"""
    if st.get("paired"):
        body = (
            risk
            + '<div class="notice ok">This host is already paired: the experimental sign-in is not needed and will not overwrite the pairing.</div>'
            + _back("/setup/mode", "/setup/verify")
        )
        return _layout("Experimental sign-in", body, step="pairing", session=session)
    if not st["writable"]:
        body = (
            risk
            + '<div class="card"><p>The service cannot write the Muse state directory. Run it on the server instead:</p><pre>sudo muse-gateway-admin experimental-login</pre></div>'
            + _back("/setup/mode", "/setup/verify")
        )
        return _layout("Experimental sign-in", body, step="pairing", session=session)
    if not session.data.get("exp_ack"):
        body = f"""{risk}<form method="post" action="/setup/experimental/accept" class="card" autocomplete="off">{_csrf(session)}
<label for="phrase">Type <code>{esc(experimental_login.RISK_PHRASE)}</code> to continue</label>
<input id="phrase" name="phrase" required spellcheck="false">
<button type="submit">Continue</button></form>{_back("/setup/mode", "")}"""
        return _layout("Experimental sign-in", body, step="pairing", session=session)
    flow = _exp_flow(request)
    phase = flow.phase if flow else "new"
    if phase in ("new", "failed", "minted"):
        form = f"""<form method="post" action="/setup/experimental/send" class="card" autocomplete="off">{_csrf(session)}
<label for="contact">Email or phone number of your Muse account</label>
<input id="contact" name="contact" required maxlength="254" spellcheck="false">
<label for="region">Region code for phone numbers (optional, e.g. IT)</label>
<input id="region" name="region" maxlength="4" spellcheck="false">
<button type="submit">Send code</button></form>"""
    elif phase == "otp_sent":
        form = _code_form(session, "/setup/experimental/confirm", "Code received")
    elif phase == "account_selection_required" and flow is not None:
        opts = "".join(
            f'<label class="choice"><input type="radio" name="account" value="{esc(a["ref"])}" required><span>{esc(a["label"])}</span></label>'
            for a in flow.accounts()
        )
        form = f'<form method="post" action="/setup/experimental/account" class="card">{_csrf(session)}{opts}<button type="submit">Use this account</button></form>'
    elif phase in ("two_factor_required", "two_factor_code_sent") and flow is not None:
        opts = "".join(f'<option value="{esc(m["id"])}">{esc(m["type"])}</option>' for m in flow.two_factor_methods())
        form = f"""<form method="post" action="/setup/experimental/two-factor" class="card" autocomplete="off">{_csrf(session)}
<label for="m">Second factor</label><select id="m" name="method">{opts}</select>
<label for="c2">Code (leave empty to have it sent)</label><input id="c2" name="code" inputmode="numeric" maxlength="10">
<button type="submit">Continue</button></form>"""
    elif phase == "authenticated":
        form = f"""<form method="post" action="/setup/experimental/finish" class="card">{_csrf(session)}
<p>Signed in. The next step mints device credentials for this gateway's own gadget id, verifies them and saves
<code>pairing.json</code> (0600). The sign-in session is discarded right after.</p>
<button type="submit">Create pairing</button></form>"""
    else:
        form = ""
    cancel = (
        f'<form method="post" action="/setup/experimental/cancel" class="inline">{_csrf(session)}<button class="link" type="submit">Cancel and forget this attempt</button></form>'
        if flow
        else ""
    )
    body = risk + form + cancel + _back("/setup/mode", "")
    return _layout("Experimental sign-in", body, step="pairing", session=session)


def _code_form(session: setup_state.Session, action: str, label: str) -> str:
    return f"""<form method="post" action="{action}" class="card" autocomplete="off">{_csrf(session)}
<label for="code">{esc(label)}</label><input id="code" name="code" required inputmode="numeric" maxlength="10" autocomplete="one-time-code">
<button type="submit">Confirm</button></form>"""


def _back(back: str, nxt: str) -> str:
    n = f'<a class="button" href="{nxt}">Continue</a>' if nxt else ""
    return f'<div class="actions"><a class="button secondary" href="{back}">Back</a>{n}</div>'


async def exp_accept(request: web.Request) -> web.StreamResponse:
    _exp_enabled(request)
    form = await request.post()
    if str(form.get("phrase", "")).strip() != experimental_login.RISK_PHRASE:
        _flash(request, "error", "The phrase does not match.")
    else:
        request[R_SESSION].data["exp_ack"] = True
        pairing_tools.audit(request.app[K_CFG].audit_file, "experimental_risk_accepted", source="wizard")
    raise web.HTTPSeeOther("/setup/experimental")


async def _exp_step(request: web.Request, fn) -> web.StreamResponse:
    _exp_enabled(request)
    cfg = request.app[K_CFG]
    session = request[R_SESSION]
    if not session.data.get("exp_ack"):
        raise web.HTTPSeeOther("/setup/experimental")
    form = await request.post()
    try:
        msg = await fn(session, form)
        if msg:
            _flash(request, "ok", msg)
    except experimental_login.ExperimentalError as exc:
        pairing_tools.audit(cfg.audit_file, "experimental_step", outcome="failed", reason=str(exc)[:120])
        _flash(request, "error", str(exc))
    raise web.HTTPSeeOther("/setup/experimental")


async def exp_send(request: web.Request) -> web.StreamResponse:
    async def fn(session, form):
        old = session.data.pop("exp", None)
        if old is not None:
            old.wipe()
        flow = experimental_login.ExperimentalLogin(request.app[K_ENDPOINTS], request.app[K_CFG].user_agent)
        session.data["exp"] = flow
        await flow.send_code(str(form.get("contact", "")), str(form.get("region", "")))
        pairing_tools.audit(
            request.app[K_CFG].audit_file,
            "experimental_code_sent",
            contact_kind="email" if "@" in str(form.get("contact", "")) else "phone",
        )
        return "Code sent. Check your email or phone."

    return await _exp_step(request, fn)


async def exp_confirm(request: web.Request) -> web.StreamResponse:
    async def fn(session, form):
        flow = _need_flow(request)
        return _phase_msg(await flow.confirm_code(str(form.get("code", ""))))

    return await _exp_step(request, fn)


async def exp_account(request: web.Request) -> web.StreamResponse:
    async def fn(session, form):
        return _phase_msg(await _need_flow(request).select_account(str(form.get("account", ""))))

    return await _exp_step(request, fn)


async def exp_two_factor(request: web.Request) -> web.StreamResponse:
    async def fn(session, form):
        flow = _need_flow(request)
        res = await flow.two_factor(str(form.get("method", "")), str(form.get("code", "")))
        if res == "two_factor_code_sent":
            return "Second-factor code sent."
        return _phase_msg(res)

    return await _exp_step(request, fn)


async def exp_finish(request: web.Request) -> web.StreamResponse:
    cfg = request.app[K_CFG]

    async def fn(session, form):
        flow = _need_flow(request)
        sdk = _sdk_token(cfg.muse_state_dir)
        if not sdk:
            flow.wipe()
            raise experimental_login.ExperimentalError("save the SDK token first (step 2)")
        res = await experimental_login.finish(
            flow, state_dir=cfg.muse_state_dir, backups_dir=cfg.backups_dir, audit_file=cfg.audit_file, sdk_token=sdk
        )
        session.data.pop("exp", None)
        _mark(request, "pairing")
        return f"Pairing created for gadget {res['node_id']}."

    return await _exp_step(request, fn)


async def exp_cancel(request: web.Request) -> web.StreamResponse:
    flow = request[R_SESSION].data.pop("exp", None)
    if flow is not None:
        flow.wipe()
    _flash(request, "ok", "Attempt discarded.")
    raise web.HTTPSeeOther("/setup/experimental")


def _need_flow(request: web.Request) -> experimental_login.ExperimentalLogin:
    flow = _exp_flow(request)
    if flow is None:
        raise experimental_login.ExperimentalError("no sign-in in progress (it may have expired); start again")
    return flow


def _phase_msg(phase: str) -> str:
    return {
        "authenticated": "Signed in.",
        "account_selection_required": "Choose the account.",
        "two_factor_required": "A second factor is required.",
    }.get(phase, "")


def _sdk_token(state_dir: Path) -> str | None:
    token = os.environ.get("MUSEGADGET_SDK_TOKEN", "").strip()
    if not token:
        try:
            token = (state_dir / pairing_tools.SDK_TOKEN_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return token if not pairing_tools.validate_sdk_token(token) else None


# ----------------------------------------------------------------------------- static + wiring
async def static(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    types = {"setup.css": "text/css", "setup.js": "text/javascript"}
    if name not in types:
        raise web.HTTPNotFound()
    data = resources.files("muse_gateway").joinpath("static", name).read_bytes()
    return web.Response(body=data, content_type=types[name], headers={"Cache-Control": "no-store"})


K_ENDPOINTS = web.AppKey("exp_endpoints", Endpoints)
K_FETCH = web.AppKey("pairing_fetch", object)  # tests inject a fake fetch_vms


def register(app: web.Application) -> None:
    app[K_SESSIONS] = setup_state.Sessions()
    if K_ENDPOINTS not in app:
        app[K_ENDPOINTS] = Endpoints.from_env() if app[K_CFG].experimental_login else Endpoints()
    r = app.router
    r.add_get("/setup", index)
    r.add_get("/setup/", index)
    r.add_post("/setup/login", login)
    r.add_post("/setup/logout", logout)
    r.add_get("/setup/static/{name}", static)
    r.add_get("/setup/api/status", api_status)
    r.add_get("/setup/preflight", preflight)
    r.add_get("/setup/sdk-token", sdk_token_page)
    r.add_post("/setup/sdk-token", sdk_token_save)
    r.add_get("/setup/mode", mode_page)
    r.add_post("/setup/mode", mode_save)
    r.add_get("/setup/pairing", pairing_page)
    r.add_post("/setup/import", import_files)
    r.add_get("/setup/verify", verify_page)
    r.add_post("/setup/verify", verify_run)
    r.add_get("/setup/api-token", api_token_page)
    r.add_post("/setup/api-token", api_token_create)
    r.add_get("/setup/finish", finish_page)
    r.add_post("/setup/finish", finish_close)
    r.add_get("/setup/experimental", exp_page)
    r.add_post("/setup/experimental/accept", exp_accept)
    r.add_post("/setup/experimental/send", exp_send)
    r.add_post("/setup/experimental/confirm", exp_confirm)
    r.add_post("/setup/experimental/account", exp_account)
    r.add_post("/setup/experimental/two-factor", exp_two_factor)
    r.add_post("/setup/experimental/finish", exp_finish)
    r.add_post("/setup/experimental/cancel", exp_cancel)
