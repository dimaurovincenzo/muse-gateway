"""HTTP server: public API (token = side chat) and a separate loopback-only admin listener."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import signal
import time
from pathlib import Path

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import __version__, logs, media, metrics
from .config import Config
from .muse import MuseBackend, MuseError, MuseLike, TurnRequest, TurnResult, normalize_history
from .queue import Busy, TurnQueue
from .ratelimit import TokenBucket
from .store import Store, TokenRow

log = logging.getLogger("muse_gateway.http")

K_TOKEN = web.RequestKey("token", TokenRow)
K_CFG = web.AppKey("cfg", Config)
K_STORE = web.AppKey("store", Store)
K_MUSE = web.AppKey("muse", MuseLike)
K_QUEUE = web.AppKey("queue", TurnQueue)
K_RL = web.AppKey("rl", TokenBucket)
K_ADMIN = web.AppKey("admin_token", str)


PUBLIC_PATHS = ("/v1/health", "/v1/openapi.json", "/v1/docs")
_ERR_TYPE = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
}


_HTTP_CODE = {404: "not_found", 405: "method_not_allowed", 413: "request_too_large"}


def jerr(status: int, code: str, message: str, headers: dict | None = None, param: str | None = None) -> web.Response:
    """Errors in OpenAI format: {"error": {"message", "type", "param", "code"}} (native endpoints too)."""
    etype = _ERR_TYPE.get(status, "api_error" if status >= 500 else "invalid_request_error")
    return web.json_response(
        {"error": {"message": message, "type": etype, "param": param, "code": code}}, status=status, headers=headers
    )


def client_ip(request: web.Request) -> str:
    peer = request.remote or ""
    xff = request.headers.get("X-Forwarded-For", "")
    if peer in ("127.0.0.1", "::1") and xff:
        return xff.split(",")[0].strip()
    return peer


# ----------------------------------------------------------------------------- middlewares
@web.middleware
async def observe(request: web.Request, handler):
    t0 = time.monotonic()
    route = request.match_info.route.resource.canonical if request.match_info.route.resource else "unmatched"
    status = 500
    try:
        resp = await handler(request)
        status = resp.status
        return resp
    except web.HTTPException as exc:
        status = exc.status
        if status < 400 or (request.app[K_ADMIN] and request.path.startswith("/setup")):  # the setup page is HTML
            raise
        # aiohttp's own errors (unknown route, wrong method, body too large) in the API's JSON error format
        code = _HTTP_CODE.get(status, "http_error")
        message = exc.reason.lower() if exc.reason else "error"
        if status == 413:
            message = f"request body too large (max {request.app[K_CFG].max_body_mb} MB)"
        return jerr(status, code, message, headers={k: v for k, v in exc.headers.items() if k == "Allow"})
    except Exception:
        log.exception("unhandled error", extra={"fields": {"route": route}})
        status = 500
        return jerr(500, "internal", "internal error")
    finally:
        metrics.REQUESTS.labels(route, str(status)).inc()
        tok = request.get(K_TOKEN)
        logs.event(
            log,
            "http",
            method=request.method,
            route=route,
            status=status,
            ms=round((time.monotonic() - t0) * 1000),
            ip=client_ip(request),
            token=tok.id if tok else None,
        )


@web.middleware
async def auth(request: web.Request, handler):
    if request.path in PUBLIC_PATHS or not request.path.startswith("/v1/"):
        return await handler(request)
    raw = request.headers.get("Authorization", "")
    token = raw[7:].strip() if raw[:7].lower() == "bearer " else request.headers.get("X-API-Key", "").strip()
    if not token:
        metrics.AUTH_FAIL.labels("missing").inc()
        return jerr(401, "unauthorized", "missing API token", {"WWW-Authenticate": "Bearer"})
    row = request.app[K_STORE].by_token(token)
    if row is None or not row.active:
        metrics.AUTH_FAIL.labels("revoked" if row else "invalid").inc()
        return jerr(401, "unauthorized", "invalid API token", {"WWW-Authenticate": "Bearer"})
    ok, wait = request.app[K_RL].allow(row.id, row.rate_per_min)
    if not ok:
        metrics.RATE_LIMITED.inc()
        return jerr(429, "rate_limited", "too many requests", {"Retry-After": str(max(1, int(wait + 0.99)))})
    request[K_TOKEN] = row
    request.app[K_STORE].touch(row.id)
    return await handler(request)


# ----------------------------------------------------------------------------- input parsing
async def parse_turn_request(request: web.Request, kind_hint: str) -> TurnRequest:
    """JSON {message, voice, image_base64, image_mime, audio_base64}, multipart (message, voice, image, audio)
    or a raw image/* or audio/* body."""
    ctype = request.content_type or ""
    req = TurnRequest(kind="text")
    image = audio = None
    q = request.query
    if ctype.startswith("multipart/"):
        form = await request.post()
        req.message = str(form.get("message") or "")
        req.voice_out = str(form.get("voice") or "").lower() in ("1", "true", "yes", "si")
        for name in ("image", "audio"):
            f = form.get(name)
            if f is not None and hasattr(f, "file"):
                data = f.file.read()
                image, audio = (data, audio) if name == "image" else (image, data)
    elif ctype == "application/json" or not ctype:
        try:
            body = await request.json() if request.can_read_body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise media.MediaError("invalid JSON") from None
        if not isinstance(body, dict):
            raise media.MediaError("the body must be a JSON object")
        req.message = str(body.get("message") or "")
        req.voice_out = bool(body.get("voice"))
        try:
            if body.get("image_base64"):
                image = base64.b64decode(body["image_base64"], validate=True)
            if body.get("audio_base64"):
                audio = base64.b64decode(body["audio_base64"], validate=True)
        except (ValueError, TypeError):
            raise media.MediaError("invalid base64") from None
    elif ctype.startswith("image/"):
        image = await request.read()
        req.message = q.get("message", "")
    elif ctype.startswith("audio/") or ctype == "application/octet-stream":
        audio = await request.read()
        req.message = q.get("message", "")
    else:
        raise media.MediaError(f"unsupported content type: {ctype}")
    if q.get("voice", "").lower() in ("1", "true", "yes"):
        req.voice_out = True
    if kind_hint == "voice":
        req.voice_out = True
    if image is not None:
        req.image, req.image_mime = await asyncio.to_thread(media.prepare_image, image)
        req.kind = "image"
        req.message = req.message or "Look at this image."
    elif audio is not None:
        req.wav = await asyncio.to_thread(media.audio_to_wav, audio)
        req.kind = "audio"
        req.message = req.message or "(voice message)"
    if kind_hint == "image" and req.kind != "image":
        raise media.MediaError("missing image")
    if kind_hint == "audio" and req.kind != "audio":
        raise media.MediaError("missing audio")
    if req.kind == "text" and not req.message.strip():
        raise media.MediaError("missing message")
    if len(req.message) > 32000:
        raise media.MediaError("message too long (max 32000 characters)")
    return req


# ----------------------------------------------------------------------------- turn execution
async def run_turn(
    app: web.Application, tok: TokenRow, req: TurnRequest, on_event=None, audio_format: str = "mp3"
) -> dict:
    t0 = time.monotonic()
    kind = req.kind + ("+voice" if req.voice_out else "")
    outcome = "error"
    try:
        async with app[K_QUEUE].slot(tok.session_id) as waited:
            if on_event:
                await on_event("started", {"queue_s": round(waited, 3)})
            res: TurnResult = await app[K_MUSE].turn(tok.session_id, req, on_event)
        out = await build_result(app, tok, req, res, audio_format)
        out["timings"]["queue_s"] = round(waited, 3)
        out["timings"]["total_s"] = round(time.monotonic() - t0, 3)
        outcome = "partial" if res.partial else "ok"
        if res.t_first is not None:
            metrics.FIRST_TEXT_SECONDS.labels(kind).observe(res.t_first)
        logs.event(
            log,
            "turn",
            token=tok.id,
            kind=kind,
            outcome=outcome,
            total_s=out["timings"]["total_s"],
            first_s=res.t_first,
            chars=len(out["text"]),
            images=len(out["images"]),
            audio=bool(out["audio"]),
            second_round=res.second_round,
            recovered=res.recovered,
        )
        return out
    finally:
        metrics.TURN_SECONDS.labels(kind, outcome).observe(time.monotonic() - t0)


def _file_url(app: web.Application, fid: str) -> str:
    return f"{app[K_CFG].public_prefix}/v1/files/{fid}"


async def build_result(app, tok: TokenRow, req: TurnRequest, res: TurnResult, audio_format: str) -> dict:
    store = app[K_STORE]
    images = []
    for img in res.images:
        fid = store.add_file(tok.id, "image", muse_path=img["muse_path"], mime=img.get("mime"), label=img.get("label"))
        images.append({"id": fid, "url": _file_url(app, fid), "mime": img.get("mime"), "label": img.get("label")})
    audio = None
    final = res.final or ({"id": res.messages[-1]["id"], "text": res.messages[-1]["text"]} if res.messages else None)
    if req.voice_out and (res.audios or final):
        src, data = None, b""
        try:
            if res.audios:
                data, src = await app[K_MUSE].fetch(res.audios[-1]), "muse_generated"
            elif final and final.get("id"):
                data, src = await app[K_MUSE].tts(final["id"]), "muse_tts"
            if len(data) < 500:
                raise MuseError("empty audio")
            mime = media.sniff_audio(data)
            if audio_format == "ogg" and mime != "audio/ogg":
                data, mime = await asyncio.to_thread(media.to_ogg_opus, data), "audio/ogg"
            ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/wav": "wav"}.get(mime, "bin")
            fdir = app[K_CFG].files_dir / tok.id
            fdir.mkdir(parents=True, exist_ok=True)
            fid = store.add_file(tok.id, "voice", mime=mime, label=final["text"][:200] if final else None)
            path = fdir / f"{fid}.{ext}"
            path.write_bytes(data)
            os.chmod(path, 0o600)
            store.set_local_path(fid, str(path))
            audio = {
                "id": fid,
                "url": _file_url(app, fid),
                "mime": mime,
                "bytes": len(data),
                "source": src,
                "duration_s": await asyncio.to_thread(media.duration_s, data),
                "text": final["text"] if final else "",
            }
        except Exception as exc:  # noqa: BLE001
            logs.event(log, "audio not obtained", logging.WARNING, token=tok.id, err=type(exc).__name__)
    return {
        "text": (final["text"] if (req.voice_out and final) else res.text),
        "messages": res.messages,
        "final": final,
        "images": images,
        "audio": audio,
        "partial": res.partial,
        "recovered": res.recovered,
        "second_round": res.second_round,
        "user_message_ids": res.user_message_ids,
        "timings": {"ack_s": _r(res.t_ack), "first_text_s": _r(res.t_first), "muse_s": _r(res.t_done)},
    }


def _r(v):
    return round(v, 3) if v is not None else None


# ----------------------------------------------------------------------------- public handlers
async def h_health(request: web.Request) -> web.Response:
    h = await request.app[K_MUSE].health()
    return web.json_response(
        {
            "status": "ok" if h.get("link_up") else "degraded",
            "version": __version__,
            "muse_link": "up" if h.get("link_up") else "down",
        }
    )


async def h_me(request: web.Request) -> web.Response:
    t: TokenRow = request[K_TOKEN]
    return web.json_response(
        {
            "token_id": t.id,
            "name": t.name,
            "created_at": t.created_at,
            "chat_ready": t.chat_ready_at is not None,
            "rate_per_min": t.rate_per_min or request.app[K_CFG].rate_per_min,
        }
    )


def _turn_handler(kind_hint: str):
    async def handler(request: web.Request) -> web.Response:
        try:
            req = await parse_turn_request(request, kind_hint)
        except media.MediaError as exc:
            return jerr(400, "bad_request", str(exc))
        fmt = "ogg" if request.query.get("audio_format") == "ogg" else "mp3"
        try:
            out = await run_turn(request.app, request[K_TOKEN], req, audio_format=fmt)
        except Busy as exc:
            return jerr(503, "busy", "chat busy or queue full, retry later", {"Retry-After": str(int(exc.retry_after))})
        except MuseError as exc:
            return jerr(exc.status, "muse_error", str(exc))
        accept = request.headers.get("Accept", "")
        if req.voice_out and out["audio"] and accept.startswith("audio/"):
            f = request.app[K_STORE].get_file(request[K_TOKEN].id, out["audio"]["id"])
            assert f is not None
            return web.Response(
                body=Path(f["local_path"]).read_bytes(),
                content_type=out["audio"]["mime"],
                headers={"X-Muse-Text": json.dumps(out["text"])[:4000].encode("ascii", "backslashreplace").decode()},
            )
        return web.json_response(out)

    return handler


async def h_stream(request: web.Request) -> web.StreamResponse:
    try:
        req = await parse_turn_request(request, "any")
    except media.MediaError as exc:
        return jerr(400, "bad_request", str(exc))
    resp = web.StreamResponse(
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
    await resp.prepare(request)
    lock = asyncio.Lock()

    async def send(ev: str, data: dict):
        async with lock:
            await resp.write(f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())

    async def heartbeat():
        while True:
            await asyncio.sleep(15)
            async with lock:
                await resp.write(b": ping\n\n")

    hb = asyncio.create_task(heartbeat())
    await send("queued", {})
    fmt = "ogg" if request.query.get("audio_format") == "ogg" else "mp3"
    try:
        out = await run_turn(request.app, request[K_TOKEN], req, on_event=send, audio_format=fmt)
        await send("done", out)
    except Busy:
        await send("error", {"code": "busy", "message": "chat busy or queue full, retry later"})
    except MuseError as exc:
        await send("error", {"code": "muse_error", "message": str(exc)})
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    finally:
        hb.cancel()
    try:
        await resp.write_eof()
    except ConnectionResetError:
        pass
    return resp


async def h_history(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(100, int(request.query.get("limit", "50"))))
    except ValueError:
        return jerr(400, "bad_request", "invalid limit")
    try:
        evs = await request.app[K_MUSE].history_raw(request[K_TOKEN].session_id, limit)
    except MuseError as exc:
        return jerr(exc.status, "muse_error", str(exc))
    items = normalize_history(evs)
    return web.json_response({"items": items, "count": len(items)})


async def h_file(request: web.Request) -> web.StreamResponse:
    tok: TokenRow = request[K_TOKEN]
    f = request.app[K_STORE].get_file(tok.id, request.match_info["id"])
    if not f:
        return jerr(404, "not_found", "file not found")
    if f["local_path"] and Path(f["local_path"]).exists():
        return web.Response(
            body=Path(f["local_path"]).read_bytes(), content_type=f["mime"] or "application/octet-stream"
        )
    if f["muse_path"]:
        try:
            data = await request.app[K_MUSE].fetch(f["muse_path"])
        except MuseError as exc:
            return jerr(exc.status, "muse_error", str(exc))
        except Exception:  # noqa: BLE001
            return jerr(502, "muse_error", "download failed")
        mime = f["mime"] or media.sniff_image(data) or "application/octet-stream"
        if mime.startswith("image/") and media.sniff_image(data):
            mime = media.sniff_image(data)
        return web.Response(body=data, content_type=mime)
    return jerr(404, "not_found", "file not available")


# ----------------------------------------------------------------------------- admin
@web.middleware
async def admin_auth(request: web.Request, handler):
    if request.remote not in ("127.0.0.1", "::1"):
        return jerr(403, "forbidden", "localhost only")
    if request.path == "/setup" or request.path.startswith("/setup/"):
        from . import setup_web

        return await setup_web.guard(request, handler)
    if request.path == "/metrics":
        return await handler(request)
    raw = request.headers.get("Authorization", "")
    given = raw[7:].strip() if raw[:7].lower() == "bearer " else ""
    if not given or not hmac.compare_digest(given.encode(), request.app[K_ADMIN].encode()):
        metrics.AUTH_FAIL.labels("admin").inc()
        return jerr(401, "unauthorized", "invalid admin token")
    return await handler(request)


async def create_chat(app: web.Application, row: TokenRow, extra: str = "") -> dict:
    intro = app[K_CFG].chat_intro.format(name=row.name, extra=(extra.strip() + " ") if extra else "")
    req = TurnRequest(kind="text", message=intro)
    async with app[K_QUEUE].slot(row.session_id):
        res = await app[K_MUSE].turn(row.session_id, req)
    exists = await app[K_MUSE].chat_exists(row.session_id)
    if not exists:
        raise MuseError("the side chat was not created", 502)
    app[K_STORE].mark_ready(row.id)
    return {"intro_reply": res.text[:200], "chat_exists": exists, "seconds": _r(res.t_done)}


async def a_create(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return jerr(400, "bad_request", "invalid JSON")
    store = request.app[K_STORE]
    try:
        token, row = store.create_token(str(body.get("name") or ""), body.get("rate_per_min"))
    except ValueError as exc:
        return jerr(400, "bad_request", str(exc))
    try:
        chat = await create_chat(request.app, row, str(body.get("instructions") or ""))
    except (MuseError, Busy) as exc:
        store.revoke(row.id)  # never delete: the token stays recorded as revoked
        logs.event(log, "token creation failed", logging.WARNING, token=row.id, err=type(exc).__name__)
        return jerr(502, "chat_not_created", f"side chat not created ({exc}); token {row.id} revoked")
    _refresh_tokens_gauge(request.app)
    logs.event(log, "token created", token=row.id, name=row.name)
    return web.json_response({"token": token, "token_info": row.public(), "chat": chat}, status=201)


async def a_list(request: web.Request) -> web.Response:
    return web.json_response({"tokens": [t.public() for t in request.app[K_STORE].list()]})


async def a_revoke(request: web.Request) -> web.Response:
    row = request.app[K_STORE].revoke(request.match_info["tid"])
    if not row:
        return jerr(404, "not_found", "token not found")
    _refresh_tokens_gauge(request.app)
    logs.event(log, "token revoked", token=row.id)
    return web.json_response({"token_info": row.public()})


async def a_health(request: web.Request) -> web.Response:
    q = request.app[K_QUEUE]
    return web.json_response(
        {
            "version": __version__,
            "muse": await request.app[K_MUSE].health(),
            "queue": {"inflight": q.inflight, "queued": q.queued, "max": q.max_concurrent},
            "tokens_active": sum(1 for t in request.app[K_STORE].list() if t.active),
        }
    )


async def a_metrics(request: web.Request) -> web.Response:
    return web.Response(body=generate_latest(metrics.REGISTRY), headers={"Content-Type": CONTENT_TYPE_LATEST})


def _refresh_tokens_gauge(app):
    metrics.TOKENS_ACTIVE.set(sum(1 for t in app[K_STORE].list() if t.active))


# ----------------------------------------------------------------------------- wiring
def _shared(app: web.Application, cfg: Config, store: Store, muse, queue: TurnQueue, admin_token: str):
    app[K_CFG], app[K_STORE], app[K_MUSE], app[K_QUEUE], app[K_ADMIN] = cfg, store, muse, queue, admin_token
    app[K_RL] = TokenBucket(cfg.rate_per_min, cfg.rate_burst)


def build_public_app(cfg: Config, store: Store, muse, queue: TurnQueue) -> web.Application:
    app = web.Application(middlewares=[observe, auth], client_max_size=cfg.max_body_mb * 1024 * 1024)
    _shared(app, cfg, store, muse, queue, "")
    app.router.add_get("/v1/health", h_health)
    app.router.add_get("/v1/me", h_me)
    app.router.add_post("/v1/chat", _turn_handler("text"))
    app.router.add_post("/v1/chat/stream", h_stream)
    app.router.add_post("/v1/chat/image", _turn_handler("image"))
    app.router.add_post("/v1/chat/audio", _turn_handler("audio"))
    app.router.add_post("/v1/chat/voice", _turn_handler("voice"))
    app.router.add_get("/v1/chat/history", h_history)
    app.router.add_get("/v1/files/{id}", h_file)
    from . import openai_compat

    openai_compat.register(app)
    from . import openapi

    openapi.register(app)
    return app


def build_admin_app(cfg: Config, store: Store, muse, queue: TurnQueue, admin_token: str) -> web.Application:
    app = web.Application(middlewares=[observe, admin_auth], client_max_size=1024 * 1024)
    _shared(app, cfg, store, muse, queue, admin_token)
    app.router.add_get("/metrics", a_metrics)
    app.router.add_get("/admin/health", a_health)
    app.router.add_get("/admin/tokens", a_list)
    app.router.add_post("/admin/tokens", a_create)
    app.router.add_post("/admin/tokens/{tid}/revoke", a_revoke)
    from . import setup_web

    setup_web.register(app)
    return app


async def _keepalive(muse: MuseBackend, every: float = 60.0):
    while True:
        try:
            await muse.probe()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(every)


async def serve(cfg: Config) -> None:
    if not cfg.admin_token_file.exists():
        raise SystemExit(f"admin token missing: {cfg.admin_token_file}")
    admin_token = cfg.admin_token_file.read_text().strip()
    if len(admin_token) < 32:
        raise SystemExit("admin token too short (at least 32 characters)")
    cfg.files_dir.mkdir(parents=True, exist_ok=True)
    store = Store(cfg.db_path)
    muse = MuseBackend(cfg)
    queue = TurnQueue(cfg.max_concurrent_turns, cfg.queue_wait_s)
    pub = build_public_app(cfg, store, muse, queue)
    adm = build_admin_app(cfg, store, muse, queue, admin_token)
    _refresh_tokens_gauge(pub)
    runners = []
    for app, port in ((pub, cfg.port), (adm, cfg.admin_port)):
        r = web.AppRunner(app, access_log=None)
        await r.setup()
        await web.TCPSite(r, cfg.host if app is pub else "127.0.0.1", port).start()
        runners.append(r)
    logs.event(log, "listening", host=cfg.host, port=cfg.port, admin_port=cfg.admin_port, version=__version__)
    ka = asyncio.create_task(_keepalive(muse))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    ka.cancel()
    for r in runners:
        await r.cleanup()
    await muse.link.close()
    store.close()


def main() -> None:
    logs.setup(os.environ.get("MGW_LOG_LEVEL", "INFO"))
    asyncio.run(serve(Config.from_env()))


if __name__ == "__main__":
    main()
