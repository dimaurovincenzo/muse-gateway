"""End-to-end API tests on a fake backend: auth, token->chat isolation, SSE, revocation, admin, queue."""

import asyncio
import io
import json

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from fake_muse import FakeMuse
from PIL import Image

from muse_gateway.app import build_admin_app, build_public_app
from muse_gateway.config import Config
from muse_gateway.queue import TurnQueue
from muse_gateway.store import Store

ADMIN = "a" * 40


def run(coro):
    return asyncio.run(coro)


class Env:
    def __init__(self, tmp_path, delay=0.0, max_concurrent=3, queue_wait=5.0, rate=600, burst=50):
        self.cfg = Config(
            data_dir=tmp_path,
            rate_per_min=rate,
            rate_burst=burst,
            max_concurrent_turns=max_concurrent,
            queue_wait_s=queue_wait,
        )
        self.store = Store(self.cfg.db_path)
        self.muse = FakeMuse(delay)
        self.queue = TurnQueue(max_concurrent, queue_wait)

    async def __aenter__(self):
        self.pub = TestClient(TestServer(build_public_app(self.cfg, self.store, self.muse, self.queue)))
        self.adm = TestClient(TestServer(build_admin_app(self.cfg, self.store, self.muse, self.queue, ADMIN)))
        await self.pub.start_server()
        await self.adm.start_server()
        return self

    async def __aexit__(self, *a):
        await self.pub.close()
        await self.adm.close()

    async def create(self, name):
        r = await self.adm.post("/admin/tokens", json={"name": name}, headers={"Authorization": f"Bearer {ADMIN}"})
        assert r.status == 201, await r.text()
        return await r.json()


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_health_is_public_and_auth_required(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            assert (await e.pub.get("/v1/health")).status == 200
            assert (await e.pub.post("/v1/chat", json={"message": "x"})).status == 401
            r = await e.pub.post("/v1/chat", json={"message": "x"}, headers=H("mgw_wrong_token"))
            assert r.status == 401 and "WWW-Authenticate" in r.headers
            assert (await e.pub.get("/metrics")).status == 404
            assert (await e.pub.get("/admin/tokens")).status == 404

    run(go())


def test_admin_requires_admin_token(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            assert (await e.adm.get("/admin/tokens")).status == 401
            assert (await e.adm.get("/admin/tokens", headers=H("x" * 40))).status == 401
            assert (await e.adm.get("/admin/tokens", headers=H(ADMIN))).status == 200
            assert (await e.adm.get("/metrics")).status == 200

    run(go())


def test_tokens_isolated_chats_and_revocation(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            a, b = await e.create("svc-a"), await e.create("svc-b")
            assert a["token_info"]["session_id"] != b["token_info"]["session_id"]
            assert "token_hash" not in json.dumps(a)
            ra = await (await e.pub.post("/v1/chat", json={"message": "parola-A"}, headers=H(a["token"]))).json()
            rb = await (await e.pub.post("/v1/chat", json={"message": "parola-B"}, headers=H(b["token"]))).json()
            assert "parola-A" in ra["text"] and "parola-B" not in ra["text"]
            assert "parola-B" in rb["text"] and "parola-A" not in rb["text"]
            ha = await (await e.pub.get("/v1/chat/history", headers=H(a["token"]))).json()
            assert all("parola-B" not in i["text"] for i in ha["items"])
            r = await e.adm.post(f"/admin/tokens/{a['token_info']['id']}/revoke", headers=H(ADMIN))
            assert (await r.json())["token_info"]["active"] is False
            assert (await e.pub.post("/v1/chat", json={"message": "x"}, headers=H(a["token"]))).status == 401
            assert (await e.pub.post("/v1/chat", json={"message": "x"}, headers=H(b["token"]))).status == 200

    run(go())


def test_sse_stream(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            a = await e.create("svc")
            r = await e.pub.post("/v1/chat/stream", json={"message": "hello"}, headers=H(a["token"]))
            assert r.headers["Content-Type"].startswith("text/event-stream")
            body = (await r.read()).decode()
            events = [blk.split("\n")[0][7:] for blk in body.split("\n\n") if blk.startswith("event:")]
            assert events[0] == "queued" and "delta" in events and events[-1] == "done"
            done = json.loads([b for b in body.split("\n\n") if b.startswith("event: done")][0].split("data: ", 1)[1])
            assert "hello" in done["text"]

    run(go())


def test_image_audio_voice_inputs(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            a = await e.create("svc")
            buf = io.BytesIO()
            Image.new("RGB", (32, 32), "red").save(buf, "PNG")
            fd = FormData()
            fd.add_field("message", "what colour?")
            fd.add_field("image", buf.getvalue(), filename="x.png", content_type="image/png")
            r = await e.pub.post("/v1/chat/image", data=fd, headers=H(a["token"]))
            assert r.status == 200 and (await r.json())["text"].startswith("[image]")
            assert (await e.pub.post("/v1/chat/image", json={"message": "x"}, headers=H(a["token"]))).status == 400
            r = await e.pub.post("/v1/chat/voice", json={"message": "parla"}, headers=H(a["token"]))
            out = await r.json()
            assert out["audio"]["source"] == "muse_tts" and out["audio"]["mime"] == "audio/mpeg"
            f = await e.pub.get(f"/v1/files/{out['audio']['id']}", headers=H(a["token"]))
            assert f.status == 200 and (await f.read())[:3] == b"ID3"
            b = await e.create("altro")
            assert (await e.pub.get(f"/v1/files/{out['audio']['id']}", headers=H(b["token"]))).status == 404

    run(go())


@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="ffmpeg assente")
def test_audio_input_converted(tmp_path):
    import subprocess

    wav = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-f", "ogg", "pipe:1"],
        capture_output=True,
    ).stdout

    async def go():
        async with Env(tmp_path) as e:
            a = await e.create("svc")
            r = await e.pub.post("/v1/chat/audio", data=wav, headers={**H(a["token"]), "Content-Type": "audio/ogg"})
            assert r.status == 200 and (await r.json())["text"].startswith("[audio]")

    run(go())


def test_rate_limit(tmp_path):
    async def go():
        async with Env(tmp_path, rate=60, burst=2) as e:
            a = await e.create("svc")
            codes = [(await e.pub.get("/v1/me", headers=H(a["token"]))).status for _ in range(3)]
            assert codes == [200, 200, 429]

    run(go())


def test_queue_serializes_same_chat_and_caps_global(tmp_path):
    async def go():
        async with Env(tmp_path, delay=0.2, max_concurrent=2) as e:
            toks = [await e.create(f"s{i}") for i in range(3)]
            reqs = [
                e.pub.post("/v1/chat", json={"message": f"m{i}"}, headers=H(t["token"])) for t in toks for i in range(2)
            ]
            res = await asyncio.gather(*reqs)
            assert all(r.status == 200 for r in res)
            assert e.muse.max_concurrent <= 2

    run(go())


def test_queue_timeout_returns_503(tmp_path):
    async def go():
        async with Env(tmp_path, delay=1.0, max_concurrent=1, queue_wait=0.3) as e:
            a = await e.create("svc")
            r1, r2 = await asyncio.gather(
                e.pub.post("/v1/chat", json={"message": "1"}, headers=H(a["token"])),
                e.pub.post("/v1/chat", json={"message": "2"}, headers=H(a["token"])),
            )
            assert sorted([r1.status, r2.status]) == [200, 503]

    run(go())


def test_openai_compat(tmp_path):
    import base64 as b64

    async def go():
        async with Env(tmp_path) as e:
            a = await e.create("svc")
            r = await e.pub.get("/v1/models", headers=H(a["token"]))
            assert (await r.json())["data"][0]["id"] == "muse"
            r = await e.pub.post(
                "/v1/chat/completions",
                json={"model": "muse", "messages": [{"role": "user", "content": "x"}]},
                headers=H("mgw_wrong"),
            )
            err = await r.json()
            assert r.status == 401 and err["error"]["type"] == "authentication_error"
            body = {
                "model": "muse",
                "messages": [
                    {"role": "system", "content": "You are a brief assistant."},
                    {"role": "user", "content": "older"},
                    {"role": "assistant", "content": "..."},
                    {"role": "user", "content": "latest"},
                ],
            }
            r = await e.pub.post("/v1/chat/completions", json=body, headers=H(a["token"]))
            out = await r.json()
            assert out["object"] == "chat.completion" and out["choices"][0]["finish_reason"] == "stop"
            sent = [m["display_text"] for m in next(iter(e.muse.chats.values())) if m["event_name"] == "message.user"]
            assert "latest" in sent[-1] and "older" not in sent[-1] and "You are a brief assistant" in sent[-1]
            await e.pub.post("/v1/chat/completions", json=body, headers=H(a["token"]))
            sent = [m["display_text"] for m in next(iter(e.muse.chats.values())) if m["event_name"] == "message.user"]
            assert "You are a brief assistant" not in sent[-1]  # system forwarded only when it changes
            r = await e.pub.post("/v1/chat/completions", json={**body, "stream": True}, headers=H(a["token"]))
            raw = (await r.read()).decode()
            lines = [ln[6:] for ln in raw.split("\n") if ln.startswith("data: ")]
            assert lines[-1] == "[DONE]"
            chunks = [json.loads(ln) for ln in lines[:-1]]
            assert all(c["object"] == "chat.completion.chunk" for c in chunks)
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
            text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
            assert "latest" in text
            buf = io.BytesIO()
            Image.new("RGB", (8, 8), "blue").save(buf, "PNG")
            url = "data:image/png;base64," + b64.b64encode(buf.getvalue()).decode()
            r = await e.pub.post(
                "/v1/chat/completions",
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "colore?"},
                                {"type": "image_url", "image_url": {"url": url}},
                            ],
                        }
                    ]
                },
                headers=H(a["token"]),
            )
            assert (await r.json())["choices"][0]["message"]["content"].startswith("[image]")
            r = await e.pub.post(
                "/v1/chat/completions",
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "image_url", "image_url": {"url": "http://127.0.0.1/x.png"}}],
                        }
                    ]
                },
                headers=H(a["token"]),
            )
            assert r.status == 400  # no fetches towards internal addresses
            r = await e.pub.get("/v1/openapi.json")
            assert "/v1/chat/completions" in (await r.json())["paths"]
            assert (await e.pub.get("/v1/docs")).status == 200

    run(go())


def test_openapi_documents_every_public_route(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            spec = await (await e.pub.get("/v1/openapi.json")).json()
            routes = {
                (r.method.lower(), r.resource.canonical)
                for r in e.pub.server.app.router.routes()
                if r.resource is not None and r.method != "HEAD"
            }
            documented = {(m, p) for p, ops in spec["paths"].items() for m in ops}
            missing = {r for r in routes if r[1] not in ("/v1/openapi.json", "/v1/docs")} - documented
            assert not missing, missing

    run(go())


def test_image_url_upstream_errors_are_clear(tmp_path, monkeypatch):
    from aiohttp import web as aweb

    from muse_gateway import openai_compat

    async def no_check(host):
        return None

    monkeypatch.setattr(openai_compat, "_public_ip_only", no_check)

    async def go():
        up = aweb.Application()
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "green").save(buf, "PNG")

        async def missing(r):
            return aweb.Response(status=404)

        async def page(r):
            return aweb.Response(text="<html></html>", content_type="text/html")

        async def ok(r):
            return aweb.Response(body=buf.getvalue(), content_type="image/png")

        up.router.add_get("/missing.png", missing)
        up.router.add_get("/page.html", page)
        up.router.add_get("/ok.png", ok)
        srv = TestServer(up)
        await srv.start_server()
        try:
            async with Env(tmp_path) as e:
                a = await e.create("svc")

                async def ask(path):
                    r = await e.pub.post(
                        "/v1/chat/completions",
                        headers=H(a["token"]),
                        json={
                            "messages": [
                                {
                                    "role": "user",
                                    "content": [
                                        {"type": "text", "text": "?"},
                                        {"type": "image_url", "image_url": {"url": str(srv.make_url(path))}},
                                    ],
                                }
                            ]
                        },
                    )
                    return r.status, await r.json()

                st, body = await ask("/missing.png")
                assert (
                    st == 400
                    and body["error"]["code"] == "invalid_image_url"
                    and "HTTP 404" in body["error"]["message"]
                )
                st, body = await ask("/page.html")
                assert st == 400 and "did not return an image" in body["error"]["message"]
                st, body = await ask("/ok.png")
                assert st == 200 and body["choices"][0]["message"]["content"].startswith("[image]")
        finally:
            await srv.close()

    run(go())


def test_framework_errors_use_the_json_error_format(tmp_path):
    async def go():
        async with Env(tmp_path) as e:
            tok = (await e.create("errs"))["token"]
            r = await e.pub.get("/v1/nope", headers=H(tok))
            assert r.status == 404 and (await r.json())["error"]["code"] == "not_found"
            r = await e.pub.get("/v1/chat", headers=H(tok))
            assert (
                r.status == 405 and (await r.json())["error"]["code"] == "method_not_allowed" and "Allow" in r.headers
            )
            big = b"\0" * (13 * 1024 * 1024)
            r = await e.pub.post("/v1/chat/audio", data=big, headers={**H(tok), "Content-Type": "audio/mpeg"})
            body = await r.json()
            assert (
                r.status == 413 and body["error"]["code"] == "request_too_large" and "12 MB" in body["error"]["message"]
            )

    run(go())
