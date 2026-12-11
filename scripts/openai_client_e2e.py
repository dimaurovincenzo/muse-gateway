"""Checks with the official `openai` client (pip install openai): base_url = <gateway>/v1, api_key = gateway token.

usage: OPENAI_BASE_URL=http://127.0.0.1:8790/v1 python openai_client_e2e.py --token-file FILE
     (or MGW_TOKEN in the environment; the token is never printed)
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import time

import openai
from openai import OpenAI


def rep(name, ok, **kw):
    print(json.dumps({"test": name, "ok": bool(ok), **kw}, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--token-file")
    p.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8790/v1"))
    p.add_argument("--skip", default="")
    a = p.parse_args()
    key = open(a.token_file).read().strip() if a.token_file else os.environ["MGW_TOKEN"]
    c = OpenAI(base_url=a.base_url, api_key=key, timeout=400, max_retries=0)
    skip = set(a.skip.split(","))

    rep("models", [m.id for m in c.models.list()] == ["muse"], version=openai.__version__)

    t = time.monotonic()
    r = c.chat.completions.create(
        model="muse",
        messages=[
            {"role": "system", "content": "Answer briefly."},
            {"role": "user", "content": "What is 6 times 7? Reply with the number only."},
        ],
    )
    rep(
        "chat_non_stream",
        "42" in r.choices[0].message.content and r.object == "chat.completion",
        text=r.choices[0].message.content[:80],
        finish=r.choices[0].finish_reason,
        secs=round(time.monotonic() - t, 1),
    )

    t = time.monotonic()
    first, parts, n = None, [], 0
    stream = c.chat.completions.create(
        model="muse",
        stream=True,
        stream_options={"include_usage": True},
        messages=[{"role": "user", "content": "Write one sentence of about 40 words about the sea in winter."}],
    )
    usage = None
    for ch in stream:
        if ch.usage:
            usage = ch.usage.total_tokens
        if ch.choices and ch.choices[0].delta.content:
            n += 1
            first = first or time.monotonic() - t
            parts.append(ch.choices[0].delta.content)
    text = "".join(parts)
    rep(
        "chat_stream",
        len(text) > 60,
        chunks=n,
        first_chunk_s=round(first or -1, 2),
        total_s=round(time.monotonic() - t, 1),
        usage_total=usage,
        text=text[:100],
    )

    from PIL import Image, ImageDraw

    im = Image.new("RGB", (320, 240), (250, 220, 0))
    ImageDraw.Draw(im).ellipse((110, 70, 210, 170), fill=(0, 140, 0))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    t = time.monotonic()
    r = c.chat.completions.create(
        model="muse",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What colours are the background and the circle? One sentence."},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            }
        ],
    )
    txt = r.choices[0].message.content.lower()
    rep("chat_image_data_url", "yellow" in txt and "green" in txt, text=txt[:120], secs=round(time.monotonic() - t, 1))

    if "http_image" not in skip:
        t = time.monotonic()
        try:
            r = c.chat.completions.create(
                model="muse",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What does this image show? One sentence."},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/"
                                    "a/a7/Camponotus_flavomarginatus_ant.jpg/330px-Camponotus_flavomarginatus_ant.jpg"
                                },
                            },
                        ],
                    }
                ],
            )
            txt = r.choices[0].message.content.lower()
            rep("chat_image_http", "ant" in txt, text=txt[:120], secs=round(time.monotonic() - t, 1))
        except openai.APIError as exc:
            rep("chat_image_http", False, error=str(exc)[:200])

    try:
        c.chat.completions.create(
            model="muse",
            messages=[{"role": "user", "content": "x"}],
            extra_headers={"Authorization": "Bearer mgw_wrong_token"},
        )
        rep("wrong_token_401", False)
    except openai.AuthenticationError as exc:
        rep("wrong_token_401", exc.status_code == 401, type=(exc.body or {}).get("type"))

    if "speech" not in skip:
        t = time.monotonic()
        phrase = "The Muse gateway also works with the OpenAI client."
        audio = c.audio.speech.create(model="muse", voice="alloy", input=phrase, response_format="mp3").read()
        rep("audio_speech", len(audio) > 5000, bytes=len(audio), secs=round(time.monotonic() - t, 1))
        t = time.monotonic()
        tr = c.audio.transcriptions.create(model="muse", file=("speech.mp3", audio, "audio/mpeg"))
        rep(
            "audio_transcriptions",
            "client" in tr.text.lower() or "gateway" in tr.text.lower(),
            text=tr.text[:150],
            secs=round(time.monotonic() - t, 1),
            expected=phrase,
        )
        t = time.monotonic()
        r = c.chat.completions.create(
            model="muse",
            modalities=["text", "audio"],
            audio={"voice": "alloy", "format": "mp3"},
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Repeat what this audio says, word for word."},
                        {
                            "type": "input_audio",
                            "input_audio": {"data": base64.b64encode(audio).decode(), "format": "mp3"},
                        },
                    ],
                }
            ],
        )
        out = r.choices[0].message.audio
        data = base64.b64decode(out.data) if out else b""
        rep(
            "chat_input_audio_and_audio_output",
            len(data) > 5000 and bool(out.transcript),
            audio_bytes=len(data),
            transcript=(out.transcript or "")[:150] if out else "",
            secs=round(time.monotonic() - t, 1),
        )


if __name__ == "__main__":
    main()
