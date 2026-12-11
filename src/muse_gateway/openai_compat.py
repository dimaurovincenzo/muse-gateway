"""OpenAI-compatible endpoints: change only base_url (".../v1") and api_key (the side-chat token).

Muse keeps the history server-side in the token's chat: only the LAST `user` message of `messages` is sent.
`system` (or `developer`) messages are forwarded as instructions only when they change since the last time.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import secrets
import socket
import time
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from yarl import URL

from . import media
from .muse import MuseError, TurnRequest
from .queue import Busy

MODEL_ID = "muse"
CREATED = 1796947200  # 2026-12-11
MAX_REMOTE_IMAGE = 10 * 1024 * 1024


def _app():
    from . import app as appmod

    return appmod


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text")
        )
    return ""


async def _public_ip_only(host: str) -> None:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise media.MediaError("image_url must point to a public address")


async def fetch_image_url(url: str, user_agent: str = "muse-gateway") -> bytes:
    """Fetches image_url (data URL or public http/https). Upstream errors -> MediaError with a clear message."""
    if url.startswith("data:"):
        try:
            header, b64 = url.split(",", 1)
            if ";base64" not in header:
                raise ValueError
            return base64.b64decode(b64, validate=True)
        except (ValueError, TypeError):
            raise media.MediaError("invalid data URL (expected data:image/...;base64,...)") from None
    for _ in range(4):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise media.MediaError("image_url must be an http(s) or data URL")
        try:
            await _public_ip_only(u.hostname)
        except OSError:
            raise media.MediaError(f"image_url: cannot resolve host {u.hostname}") from None
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(url, allow_redirects=False, headers={"User-Agent": user_agent}) as r:
                    if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                        url = str(r.url.join(URL(r.headers["Location"])))
                        continue
                    if r.status != 200:
                        raise media.MediaError(f"image_url: the remote server answered HTTP {r.status}")
                    buf = bytearray()
                    async for chunk in r.content.iter_chunked(65536):
                        buf += chunk
                        if len(buf) > MAX_REMOTE_IMAGE:
                            raise media.MediaError("image_url: image larger than 10 MB")
                    data = bytes(buf)
                    if not media.sniff_image(data) and not (r.content_type or "").startswith("image/"):
                        raise media.MediaError(f"image_url: the URL did not return an image ({r.content_type})")
                    return data
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise media.MediaError(f"image_url: download failed ({type(exc).__name__})") from None
    raise media.MediaError("image_url: too many redirects")


async def build_request(app, tok, body: dict) -> TurnRequest:
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise media.MediaError("messages must be a non-empty list")
    users = [m for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
    if not users:
        raise media.MediaError("at least one message with role user is required")
    last = users[-1]
    content = last.get("content")
    text = _text_of(content)
    image = audio = None
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url" and image is None:
                iu = part.get("image_url")
                url = iu.get("url") if isinstance(iu, dict) else iu
                if isinstance(url, str):
                    image = await fetch_image_url(url, app[_app().K_CFG].user_agent)
            elif part.get("type") == "input_audio" and audio is None:
                ia = part.get("input_audio") or {}
                try:
                    audio = base64.b64decode(ia.get("data") or "", validate=True)
                except (ValueError, TypeError):
                    raise media.MediaError("input_audio.data is not valid base64") from None
    # system/developer: forwarded as instructions only when different from last time
    system = "\n".join(
        _text_of(m.get("content")) for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer")
    ).strip()
    if system and body.get("muse_forward_system", True):
        h = hashlib.sha256(system.encode()).hexdigest()
        if app[_app().K_STORE].system_hash(tok.id) != h:
            text = app[_app().K_CFG].system_prefix.format(system=system) + text
            app[_app().K_STORE].set_system_hash(tok.id, h)
    modalities = body.get("modalities") or []
    req = TurnRequest(kind="text", message=text, voice_out="audio" in modalities)
    if image is not None:
        req.image, req.image_mime = await asyncio.to_thread(media.prepare_image, image)
        req.kind = "image"
        req.message = req.message or "Look at this image."
    elif audio is not None:
        req.wav = await asyncio.to_thread(media.audio_to_wav, audio)
        req.kind = "audio"
        req.message = req.message or "(voice message)"
    if req.kind == "text" and not req.message.strip():
        raise media.MediaError("the last user message is empty")
    return req


def _usage(req: TurnRequest, text: str) -> dict:
    # Muse does not expose token counts: estimate ~4 characters per token
    p, c = max(1, len(req.message) // 4), max(1, len(text) // 4) if text else 0
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _extras(out: dict) -> dict:
    return {
        "muse": {
            "images": out["images"],
            "partial": out["partial"],
            "second_round": out["second_round"],
            "timings": out["timings"],
        }
    }


async def chat_completions(request: web.Request) -> web.StreamResponse:
    appm = _app()
    tok = request[appm.K_TOKEN]
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return appm.jerr(400, "invalid_json", "the body must be JSON")
    model = body.get("model") or MODEL_ID
    try:
        req = await build_request(request.app, tok, body)
    except media.MediaError as exc:
        code = "invalid_image_url" if str(exc).startswith(("image_url", "invalid data URL")) else "invalid_request"
        return appm.jerr(400, code, str(exc), param="messages")
    cid = "chatcmpl-" + secrets.token_hex(12)
    created = int(time.time())
    fmt = ((body.get("audio") or {}).get("format") or "mp3") if req.voice_out else "mp3"
    if not body.get("stream"):
        try:
            out = await appm.run_turn(request.app, tok, req, audio_format="ogg" if fmt == "opus" else "mp3")
        except Busy as exc:
            return appm.jerr(
                503, "busy", "chat busy or queue full, retry later", {"Retry-After": str(int(exc.retry_after))}
            )
        except MuseError as exc:
            return appm.jerr(exc.status, "muse_error", str(exc))
        msg = {"role": "assistant", "content": out["text"], "refusal": None}
        if req.voice_out and out["audio"]:
            f = request.app[appm.K_STORE].get_file(tok.id, out["audio"]["id"])
            raw = open(f["local_path"], "rb").read()
            if fmt != "mp3":
                raw, _ = await asyncio.to_thread(
                    media.convert_audio, raw, fmt if fmt in media.SPEECH_FORMATS else "mp3"
                )
            msg["audio"] = {
                "id": out["audio"]["id"],
                "data": base64.b64encode(raw).decode(),
                "expires_at": created + 86400,
                "transcript": out["audio"]["text"],
            }
        return web.json_response(
            {
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": msg,
                        "logprobs": None,
                        "finish_reason": "length" if out["partial"] else "stop",
                    }
                ],
                "usage": _usage(req, out["text"]),
                "system_fingerprint": "muse-gateway",
                **_extras(out),
            }
        )

    resp = web.StreamResponse(
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
    await resp.prepare(request)
    lock = asyncio.Lock()
    sent = {"text": ""}

    def chunk(delta: dict, finish=None, extra=None) -> bytes:
        d = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "system_fingerprint": "muse-gateway",
            "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}],
        }
        if extra:
            d.update(extra)
        return f"data: {json.dumps(d, ensure_ascii=False)}\n\n".encode()

    async def write(b: bytes):
        async with lock:
            await resp.write(b)

    async def push_text(full: str):
        # only text that extends what was already sent (OpenAI streams cannot correct)
        if full.startswith(sent["text"]) and len(full) > len(sent["text"]):
            add = full[len(sent["text"]) :]
            sent["text"] = full
            await write(chunk({"content": add}))
        elif not full.startswith(sent["text"]) and sent["text"] == "" and full:
            sent["text"] = full
            await write(chunk({"content": full}))

    async def on_event(kind: str, data: dict):
        if kind == "delta" and data.get("text"):
            await push_text(data["text"])

    async def heartbeat():
        while True:
            await asyncio.sleep(15)
            await write(b": ping\n\n")

    await write(chunk({"role": "assistant", "content": ""}))
    hb = asyncio.create_task(heartbeat())
    try:
        out = await appm.run_turn(request.app, tok, req, on_event=on_event)
        final = out["text"]
        if final.startswith(sent["text"]):
            await push_text(final)
        elif final and final not in sent["text"]:
            # the history gave a final answer different from the streamed one (second round)
            sep = "\n\n" if sent["text"] else ""
            sent["text"] += sep + final
            await write(chunk({"content": sep + final}))
        await write(chunk({}, "length" if out["partial"] else "stop", _extras(out)))
        if (body.get("stream_options") or {}).get("include_usage"):
            u: dict = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": _usage(req, final),
            }
            await write(f"data: {json.dumps(u)}\n\n".encode())
    except (Busy, MuseError) as exc:
        code, status = ("busy", 503) if isinstance(exc, Busy) else ("muse_error", getattr(exc, "status", 502))
        err = {
            "error": {
                "message": str(exc) if not isinstance(exc, Busy) else "chat busy or queue full",
                "type": "api_error",
                "param": None,
                "code": code,
            }
        }
        await write(f"data: {json.dumps(err)}\n\n".encode())
    finally:
        hb.cancel()
    await write(b"data: [DONE]\n\n")
    try:
        await resp.write_eof()
    except ConnectionResetError:
        pass
    return resp


async def models(request: web.Request) -> web.Response:
    return web.json_response({"object": "list", "data": [_model()]})


def _model():
    return {"id": MODEL_ID, "object": "model", "created": CREATED, "owned_by": "muse-gateway"}


async def model(request: web.Request) -> web.Response:
    if request.match_info["model"] != MODEL_ID:
        return _app().jerr(404, "model_not_found", f"model {request.match_info['model']} does not exist", param="model")
    return web.json_response(_model())


async def _util_turn(request, req: TurnRequest):
    appm = _app()
    tok = request[appm.K_TOKEN]
    sid = request.app[appm.K_STORE].util_session(tok.id)
    async with request.app[appm.K_QUEUE].slot(sid):
        return await request.app[appm.K_MUSE].turn(sid, req)


async def speech(request: web.Request) -> web.Response:
    """TTS: Muse has no free-text TTS; it is asked to read the text with voice output in a second
    chat of the token, and the audio of its answer is returned."""
    appm = _app()
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return appm.jerr(400, "invalid_json", "the body must be JSON")
    text = str(body.get("input") or "").strip()
    fmt = body.get("response_format") or "mp3"
    if not text:
        return appm.jerr(400, "invalid_request", "empty input", param="input")
    if len(text) > 4096:
        return appm.jerr(400, "invalid_request", "input longer than 4096 characters", param="input")
    if fmt not in media.SPEECH_FORMATS:
        return appm.jerr(400, "invalid_request", f"unsupported response_format: {fmt}", param="response_format")
    try:
        res = await _util_turn(
            request, TurnRequest(kind="text", message=request.app[appm.K_CFG].speech_prompt + text, voice_out=True)
        )
        muse = request.app[appm.K_MUSE]
        if res.audios:
            data = await muse.fetch(res.audios[-1])
        elif res.final and res.final.get("id"):
            data = await muse.tts(res.final["id"])
        else:
            return appm.jerr(502, "muse_error", "Muse produced no audio")
        data, mime = await asyncio.to_thread(media.convert_audio, data, fmt)
    except Busy:
        return appm.jerr(503, "busy", "queue full, retry later")
    except (MuseError, media.MediaError) as exc:
        return appm.jerr(getattr(exc, "status", 502), "muse_error", str(exc))
    spoken = (res.final or {}).get("text", "")
    return web.Response(
        body=data,
        content_type=mime,
        headers={"X-Muse-Spoken-Text": json.dumps(spoken)[:2000].encode("ascii", "backslashreplace").decode()},
    )


async def transcriptions(request: web.Request) -> web.Response:
    appm = _app()
    if not (request.content_type or "").startswith("multipart/"):
        return appm.jerr(400, "invalid_request", "multipart/form-data with a file field is required", param="file")
    form = await request.post()
    f = form.get("file")
    if f is None or not hasattr(f, "file"):
        return appm.jerr(400, "invalid_request", "missing audio file", param="file")
    prompt = request.app[appm.K_CFG].transcribe_prompt
    if form.get("language"):
        prompt += f" Language: {form.get('language')!s}."
    try:
        wav = await asyncio.to_thread(media.audio_to_wav, f.file.read())
        res = await _util_turn(request, TurnRequest(kind="audio", message=prompt, wav=wav))
    except media.MediaError as exc:
        return appm.jerr(400, "invalid_request", str(exc), param="file")
    except Busy:
        return appm.jerr(503, "busy", "queue full, retry later")
    except MuseError as exc:
        return appm.jerr(exc.status, "muse_error", str(exc))
    text = (res.final or {}).get("text", "") or res.text
    if (form.get("response_format") or "json") == "text":
        return web.Response(text=text, content_type="text/plain")
    return web.json_response({"text": text})


def register(app: web.Application) -> None:
    app.router.add_get("/v1/models", models)
    app.router.add_get("/v1/models/{model}", model)
    app.router.add_post("/v1/chat/completions", chat_completions)
    app.router.add_post("/v1/audio/speech", speech)
    app.router.add_post("/v1/audio/transcriptions", transcriptions)
