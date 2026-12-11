"""Live checks against a running Muse Gateway (on the server, as root).

usage: live_e2e.py --base http://127.0.0.1:8790 --token-a FILE --token-b FILE [--only test1,test2]
Tokens are read from files and never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import random
import time

import aiohttp

RESULTS = []


def report(name, ok, **info):
    RESULTS.append({"test": name, "ok": bool(ok), **info})
    print(json.dumps({"test": name, "ok": bool(ok), **info}, ensure_ascii=False), flush=True)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


async def chat(s, base, tok, message, path="/v1/chat", **kw):
    t = time.monotonic()
    async with s.post(base + path, json={"message": message, **kw}, headers=H(tok)) as r:
        body = await r.json(content_type=None)
        return r.status, body, time.monotonic() - t


async def t_auth(s, a, base, **_):
    async with s.post(base + "/v1/chat", json={"message": "x"}) as r:
        s1 = r.status
    async with s.post(base + "/v1/chat", json={"message": "x"}, headers=H("mgw_" + "x" * 43)) as r:
        s2 = r.status
    async with s.get(base + "/v1/me", headers=H(a)) as r:
        s3 = r.status
    report("auth", s1 == 401 and s2 == 401 and s3 == 200, no_token=s1, wrong_token=s2, valid=s3)


async def t_isolation(s, a, b, base, state, **_):
    word = "".join(random.choice("bcdfglmnprstvz") + random.choice("aeiou") for _ in range(4))
    state["word"] = word
    st, ra, dt = await chat(s, base, a, f"Remember this secret word for this chat: {word}. Reply only: ok")
    st2, rb, dt2 = await chat(
        s,
        base,
        b,
        "What is the secret word I told you in this chat? If I did not tell you any, reply exactly: none",
    )
    st3, ra2, dt3 = await chat(s, base, a, "What is the secret word I told you? Reply with the word only.")
    async with s.get(base + "/v1/chat/history?limit=40", headers=H(b)) as r:
        hb = await r.json()
    in_b_hist = any(word in (i.get("text") or "") for i in hb["items"])
    ok = st == st2 == st3 == 200 and word in ra2["text"].lower() and word not in rb["text"].lower() and not in_b_hist
    report(
        "isolation_a_b",
        ok,
        a_recall=ra2["text"][:80],
        b_answer=rb["text"][:120],
        b_history_has_word=in_b_hist,
        secs=[round(dt, 1), round(dt2, 1), round(dt3, 1)],
    )


async def t_text(s, a, base, **_):
    st, r, dt = await chat(s, base, a, "In one sentence: what is the capital of Portugal?")
    report(
        "text_sync",
        st == 200 and "lisbon" in r["text"].lower(),
        status=st,
        text=r.get("text", "")[:120],
        secs=round(dt, 2),
        first_text_s=r.get("timings", {}).get("first_text_s"),
    )


async def t_stream(s, a, base, **_):
    t0 = time.monotonic()
    events, first_delta, done = [], None, None
    async with s.post(
        base + "/v1/chat/stream", json={"message": "List 5 planets of the solar system, one per line."}, headers=H(a)
    ) as r:
        ctype = r.headers.get("Content-Type", "")
        buf = ""
        async for chunk in r.content.iter_any():
            buf += chunk.decode()
            while "\n\n" in buf:
                blk, buf = buf.split("\n\n", 1)
                if not blk.startswith("event:"):
                    continue
                ev = blk.split("\n")[0][7:]
                events.append(ev)
                if ev == "delta" and first_delta is None:
                    first_delta = time.monotonic() - t0
                if ev == "done":
                    done = json.loads(blk.split("data: ", 1)[1])
    report(
        "streaming_sse",
        ctype.startswith("text/event-stream") and done is not None and events.count("delta") >= 1,
        deltas=events.count("delta"),
        statuses=events.count("status"),
        first_delta_s=round(first_delta or -1, 2),
        total_s=round(time.monotonic() - t0, 2),
        text=(done or {}).get("text", "")[:100],
    )


async def t_image(s, a, base, **_):
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (400, 300), (220, 30, 30))
    d = ImageDraw.Draw(im)
    d.rectangle((150, 100, 250, 200), fill=(30, 30, 220))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    fd = aiohttp.FormData()
    fd.add_field(
        "message", "Describe the colours of this image in one sentence: background and the shape in the middle."
    )
    fd.add_field("image", buf.getvalue(), filename="test.png", content_type="image/png")
    t = time.monotonic()
    async with s.post(base + "/v1/chat/image", data=fd, headers=H(a)) as r:
        st, out = r.status, await r.json(content_type=None)
    txt = out.get("text", "").lower()
    report(
        "image_input",
        st == 200 and "red" in txt and "blue" in txt,
        status=st,
        text=txt[:140],
        secs=round(time.monotonic() - t, 1),
    )


async def t_voice(s, a, b, base, state, city, **_):
    st, out, dt = await chat(
        s, base, a, f"Answer by voice: what is the weather tomorrow in {city}?", path="/v1/chat/voice"
    )
    au = out.get("audio") or {}
    data = b""
    if au.get("id"):
        async with s.get(base + f"/v1/files/{au['id']}", headers=H(a)) as r:
            data = await r.read()
    state["voice_audio"] = data
    state["voice_file_id"] = au.get("id")
    final = (out.get("final") or {}).get("text", "")
    report(
        "voice_output",
        st == 200 and len(data) > 5000 and (au.get("duration_s") or 0) > 4,
        status=st,
        secs=round(dt, 1),
        duration_s=au.get("duration_s"),
        source=au.get("source"),
        second_round=out.get("second_round"),
        messages=[m["text"][:70] for m in out.get("messages", [])],
        spoken_text=final[:240],
    )
    if data:
        # audio input: the voice answer just received goes back to Muse (chat B) to be transcribed
        t = time.monotonic()
        async with s.post(
            base + "/v1/chat/audio?message=" + "Transcribe this audio word for word, without comments.",
            data=data,
            headers={**H(b), "Content-Type": au.get("mime", "audio/mpeg")},
        ) as r:
            st2, o2 = r.status, await r.json(content_type=None)
        report(
            "audio_input_transcription",
            st2 == 200 and len(o2.get("text", "")) > 20,
            status=st2,
            secs=round(time.monotonic() - t, 1),
            transcript=o2.get("text", "")[:300],
        )


async def t_history(s, a, base, state, **_):
    async with s.get(base + "/v1/chat/history?limit=30", headers=H(a)) as r:
        st, h = r.status, await r.json()
    roles = [i["role"] for i in h["items"]]
    report(
        "history",
        st == 200 and "user" in roles and "assistant" in roles,
        items=h["count"],
        has_word=any(state.get("word", "#") in (i.get("text") or "") for i in h["items"]),
    )


async def t_load(s, a, b, base, **_):
    qs = [
        (a, "What is 17+25? Reply with the number only."),
        (b, "What is 9*7? Reply with the number only."),
        (a, "What is 100-37? Reply with the number only."),
        (b, "What is 12*12? Reply with the number only."),
        (a, "What is 81/9? Reply with the number only."),
        (b, "What is 2^10? Reply with the number only."),
    ]
    exp = ["42", "63", "63", "144", "9", "1024"]
    t0 = time.monotonic()
    res = await asyncio.gather(*[chat(s, base, t, q) for t, q in qs])
    ok = sum(1 for (st, r, _), e in zip(res, exp, strict=True) if st == 200 and e in r.get("text", ""))
    report(
        "load_6_requests_2_chats",
        ok == len(qs),
        correct=ok,
        total=len(qs),
        wall_s=round(time.monotonic() - t0, 1),
        per_req_s=[round(d, 1) for _, _, d in res],
        statuses=[st for st, _, _ in res],
        queue_s=[r.get("timings", {}).get("queue_s") for _, r, _ in res],
    )


async def t_load_multi(s, a, b, base, extra=(), **_):
    toks = [a, b, *extra]
    jobs = []
    for i, t in enumerate(toks):
        for j in range(2):
            x, y = 3 + i, 11 + j
            jobs.append((t, f"What is {x}*{y}? Reply with the number only.", str(x * y)))
    t0 = time.monotonic()
    res = await asyncio.gather(*[chat(s, base, t, q) for t, q, _ in jobs])
    ok = sum(1 for (st, r, _), (_, _, e) in zip(res, jobs, strict=True) if st == 200 and e in r.get("text", ""))
    report(
        f"load_{len(jobs)}_requests_{len(toks)}_chats",
        ok == len(jobs),
        correct=ok,
        total=len(jobs),
        wall_s=round(time.monotonic() - t0, 1),
        per_req_s=sorted(round(d, 1) for _, _, d in res),
        statuses=sorted({st for st, _, _ in res}),
        max_queue_s=max((r.get("timings", {}).get("queue_s") or 0) for _, r, _ in res),
    )


async def t_revoked(s, a, base, extra=(), **_):
    for t in extra:
        async with s.get(base + "/v1/me", headers=H(t)) as r:
            report("revoked_token_401", r.status == 401, status=r.status)


async def t_recall_after_restart(s, a, base, state, word=None, **_):
    word = word or state.get("word")
    st, r, dt = await chat(s, base, a, "What is the secret word I told you? Reply with the word only.")
    report(
        "persistence_after_restart",
        st == 200 and word and word in r.get("text", "").lower(),
        status=st,
        text=r.get("text", "")[:80],
        secs=round(dt, 1),
    )


async def t_errors(s, a, b, base, state, **_):
    """Error handling: OpenAI-style error bodies, validation, size limit, file scoping, rate limit."""
    out = {}

    async def call(name, method, path, tok, expect, **kw):
        async with s.request(method, base + path, headers={**H(tok), **kw.pop("headers", {})}, **kw) as r:
            body = await r.json(content_type=None)
            etype = (body.get("error") or {}).get("type") if isinstance(body, dict) else None
            out[name] = (r.status, etype)
            return r.status == expect and bool(etype)

    checks = [
        await call(
            "bad_json", "POST", "/v1/chat", a, 400, data=b"{not json", headers={"Content-Type": "application/json"}
        ),
        await call("empty_message", "POST", "/v1/chat", a, 400, json={"message": ""}),
        await call("not_an_image", "POST", "/v1/chat/image", a, 400, data=_form_bad_image()),
        await call(
            "too_large",
            "POST",
            "/v1/chat/audio",
            a,
            413,
            data=b"\0" * (13 * 1024 * 1024),
            headers={"Content-Type": "audio/mpeg"},
        ),
        await call("unknown_file", "GET", "/v1/files/f_doesnotexist", a, 404),
        await call(
            "oai_empty_messages", "POST", "/v1/chat/completions", a, 400, json={"model": "muse", "messages": []}
        ),
    ]
    if state.get("voice_file_id"):
        checks.append(await call("other_tokens_file", "GET", f"/v1/files/{state['voice_file_id']}", b, 404))
    statuses = []
    for _ in range(15):
        async with s.get(base + "/v1/me", headers=H(b)) as r:
            statuses.append(r.status)
            retry = r.headers.get("Retry-After")
    checks.append(429 in statuses)
    out["rate_limit"] = (statuses.count(429), retry)
    report("errors", all(checks), **{k: list(v) for k, v in out.items()})
    await asyncio.sleep(25)  # let the bucket refill before other tests


def _form_bad_image():
    fd = aiohttp.FormData()
    fd.add_field("message", "what is this?")
    fd.add_field("image", b"this is not an image", filename="x.png", content_type="image/png")
    return fd


def _metrics(text: str) -> dict:
    vals: dict = {}
    for line in text.splitlines():
        if line.startswith("mgw_") and " " in line:
            k, v = line.rsplit(" ", 1)
            try:
                vals[k] = float(v)
            except ValueError:
                pass
    return vals


async def t_soak(s, a, b, base, extra=(), minutes=10.0, workers=4, admin="http://127.0.0.1:8791", **_):
    """Sustained load: `workers` clients for `minutes`, mixed sync and streamed turns, answers checked."""
    import subprocess

    async def scrape():
        async with s.get(admin + "/metrics") as r:
            return _metrics(await r.text())

    def mem():
        out = subprocess.run(
            ["systemctl", "show", "-p", "MemoryCurrent", "--value", "muse-gateway"], capture_output=True, text=True
        ).stdout.strip()
        return round(int(out) / 1e6, 1) if out.isdigit() else None

    toks = [a, b, *extra]
    m0, mem0 = await scrape(), mem()
    stop = time.monotonic() + minutes * 60
    lat, first, results = [], [], []

    async def worker(i):
        n = 0
        while time.monotonic() < stop:
            tok = toks[(i + n) % len(toks)]
            x, y = random.randint(11, 99), random.randint(11, 99)
            q = f"What is {x}+{y}? Reply with the number only."
            t = time.monotonic()
            try:
                if n % 3 == 2:
                    got, ft = "", None
                    async with s.post(base + "/v1/chat/stream", json={"message": q}, headers=H(tok)) as r:
                        st = r.status
                        async for raw in r.content:
                            line = raw.decode(errors="ignore")
                            if ft is None and line.startswith("event: delta"):
                                ft = time.monotonic() - t
                            if line.startswith("data: ") and '"text"' in line:
                                got = line
                    if ft is not None:
                        first.append(ft)
                else:
                    st, body, _ = await chat(s, base, tok, q)
                    got = body.get("text", "")
                ok = st == 200 and str(x + y) in got
                results.append((st, ok))
                if st == 200:
                    lat.append(time.monotonic() - t)
            except Exception as exc:  # noqa: BLE001
                results.append((type(exc).__name__, False))
            n += 1

    await asyncio.gather(*[worker(i) for i in range(workers)])
    m1, mem1 = await scrape(), mem()

    def d(key):
        return round(m1.get(key, 0) - m0.get(key, 0), 2)

    def pct(xs, p):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1) if xs else None

    statuses: dict = {}
    for st, _ in results:
        statuses[str(st)] = statuses.get(str(st), 0) + 1
    ok = sum(1 for _, o in results if o)

    def dsum(prefix, needle=""):
        return round(
            sum(v for k, v in m1.items() if k.startswith(prefix) and needle in k)
            - sum(v for k, v in m0.items() if k.startswith(prefix) and needle in k),
            2,
        )

    turns = dsum("mgw_turn_seconds_count", 'outcome="ok"')
    report(
        f"soak_{minutes:g}min_{workers}workers_{len(toks)}chats",
        ok == len(results) and len(results) > 0,
        requests=len(results),
        correct=ok,
        statuses=statuses,
        per_min=round(len(results) / minutes, 1),
        latency_p50=pct(lat, 0.5),
        latency_p95=pct(lat, 0.95),
        latency_max=pct(lat, 1.0),
        stream_first_delta_p50=pct(first, 0.5),
        metrics_turns_ok=turns,
        metrics_turn_seconds_avg=round(dsum("mgw_turn_seconds_sum", 'outcome="ok"') / turns, 2) if turns else None,
        metrics_queue_wait_avg=round(d("mgw_queue_wait_seconds_sum") / max(1, d("mgw_queue_wait_seconds_count")), 2),
        metrics_turns_failed=dsum("mgw_turn_seconds_count", 'outcome="error"'),
        metrics_link_reconnects=dsum("mgw_link_reconnects_total"),
        metrics_history_recoveries=d("mgw_history_recoveries_total"),
        link_up=m1.get("mgw_link_up"),
        memory_mb=[mem0, mem1],
    )


TESTS = {
    "auth": t_auth,
    "isolation": t_isolation,
    "text": t_text,
    "stream": t_stream,
    "image": t_image,
    "voice": t_voice,
    "history": t_history,
    "load": t_load,
    "load_multi": t_load_multi,
    "revoked": t_revoked,
    "recall": t_recall_after_restart,
    "errors": t_errors,
    "soak": t_soak,
}


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:8790")
    p.add_argument("--token-a", required=True)
    p.add_argument("--token-b", required=True)
    p.add_argument("--only", default="auth,isolation,text,stream,image,voice,history,load")
    p.add_argument("--word")
    p.add_argument("--city", default="Rome", help="city used by the voice test (weather question)")
    p.add_argument("--extra-tokens", default="", help="extra token files, comma separated")
    p.add_argument("--state", default="/var/lib/muse-gateway/e2e-state.json")
    p.add_argument("--admin", default="http://127.0.0.1:8791", help="admin listener, for /metrics (soak)")
    p.add_argument("--minutes", type=float, default=10.0, help="soak duration")
    p.add_argument("--workers", type=int, default=4, help="soak concurrent clients")
    a = p.parse_args()
    ta, tb = open(a.token_a).read().strip(), open(a.token_b).read().strip()
    extra = [open(f).read().strip() for f in a.extra_tokens.split(",") if f]
    try:
        state = json.load(open(a.state))
    except (OSError, ValueError):
        state = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=400)) as s:
        for name in a.only.split(","):
            try:
                await TESTS[name](
                    s=s,
                    a=ta,
                    b=tb,
                    base=a.base.rstrip("/"),
                    state=state,
                    word=a.word,
                    city=a.city,
                    extra=extra,
                    minutes=a.minutes,
                    workers=a.workers,
                    admin=a.admin.rstrip("/"),
                )
            except Exception as exc:  # noqa: BLE001
                report(name, False, error=f"{type(exc).__name__}: {exc}"[:200])
    state.pop("voice_audio", None)
    json.dump(state, open(a.state, "w"))
    print(json.dumps({"summary": {r["test"]: r["ok"] for r in RESULTS}}))


if __name__ == "__main__":
    asyncio.run(main())
