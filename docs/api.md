# API reference

Base URL: `https://<your-host><MGW_PUBLIC_PREFIX>` (or `http://127.0.0.1:8790` on the host).
Authentication: `Authorization: Bearer mgw_...` on every route except health and docs.
The machine-readable spec is served at `/v1/openapi.json`, with a Swagger UI at `/v1/docs`.

## Errors

Every error, native or OpenAI-compatible, uses the OpenAI shape:

```json
{"error": {"message": "invalid API token", "type": "authentication_error", "param": null, "code": "unauthorized"}}
```

| Status | When |
|---|---|
| 400 | invalid input (`bad_request`, `invalid_request`, `invalid_json`, `invalid_image_url`) |
| 401 | missing, invalid or revoked token (`unauthorized`) |
| 404 | unknown route, file or model (`not_found`, `model_not_found`) |
| 413 | body above `MGW_MAX_BODY_MB` |
| 429 | rate limit, with a `Retry-After` header (`rate_limited`) |
| 502 | Muse returned an error (`muse_error`) |
| 503 | chat busy, queue full or Muse unreachable (`busy`, `muse_error`), retry later |
| 504 | Muse did not acknowledge the message in time |

A turn that runs past `MGW_TURN_TIMEOUT_S` returns what arrived so far with `"partial": true`.

## Native endpoints

| Method | Path | Body | Notes |
|---|---|---|---|
| GET | `/v1/health` | | `{"status":"ok|degraded","muse_link":"up|down"}`, no auth |
| GET | `/v1/me` | | token id, name, creation time, chat ready, rate limit |
| POST | `/v1/chat` | JSON `{"message", "voice"?}` | synchronous text turn |
| POST | `/v1/chat/stream` | same | Server-Sent Events, see below |
| POST | `/v1/chat/image` | multipart `image` (+`message`), JSON `image_base64`, or raw `image/*` | JPEG/PNG/GIF/WebP |
| POST | `/v1/chat/audio` | multipart `audio` (+`message`), JSON `audio_base64`, or raw `audio/*` | any ffmpeg format, about 2 min |
| POST | `/v1/chat/voice` | JSON `{"message"}` | voice answer; `Accept: audio/*` returns the audio itself (final text in the `X-Muse-Text` header); `?audio_format=mp3|ogg` |
| GET | `/v1/chat/history?limit=50` | | user/assistant messages of the token's chat (1-100) |
| GET | `/v1/files/{id}` | | images and audio produced for this token |

Every turn endpoint accepts `voice=true` to also get Muse's voice answer.

### TurnResult

```json
{
  "text": "final answer text",
  "final": {"id": "msg id", "text": "..."},
  "messages": [{"id": "...", "text": "..."}],
  "images": [{"id": "f_...", "url": "/v1/files/f_...", "mime": "image/png", "label": "..."}],
  "audio": {"id": "f_...", "url": "/v1/files/f_...", "mime": "audio/mpeg", "bytes": 76000,
            "duration_s": 9.8, "source": "muse_tts", "text": "spoken text"},
  "partial": false,
  "recovered": false,
  "second_round": false,
  "user_message_ids": ["..."],
  "timings": {"ack_s": 0.4, "first_text_s": 2.1, "muse_s": 7.9}
}
```

- `messages` lists every assistant message of the turn; `final` is the last one. With voice the spoken text
  is the final message.
- `second_round` is true when Muse continued after a pause (announcement, tool, answer).
- `recovered` is true when the answer came from the history instead of the live stream.

### SSE events (`/v1/chat/stream`)

| Event | Data |
|---|---|
| `queued` | `{}`, sent as soon as the request is accepted |
| `started` | the message was accepted by Muse |
| `status` | Muse status updates (thinking, tool use) |
| `delta` | `{"text", "append"}`; `append=false` means "replace the text so far" |
| `done` | the full TurnResult |
| `error` | `{"code", "message"}`, then the stream ends |

A `: ping` comment is sent every 15 s to keep proxies from closing the connection.

## OpenAI-compatible endpoints

Point any OpenAI SDK at `base_url = <base>/v1` with `api_key = <gateway token>`.

| Method | Path | Notes |
|---|---|---|
| GET | `/v1/models`, `/v1/models/{model}` | a single model, `muse` |
| POST | `/v1/chat/completions` | `stream` true/false, `stream_options.include_usage` |
| POST | `/v1/audio/speech` | `input` (max 4096 chars), `response_format` mp3, opus, wav, flac, aac, pcm |
| POST | `/v1/audio/transcriptions` | multipart `file`, `language`?, `response_format` json or text |

`/v1/chat/completions` details:

- Muse keeps the history, so only the **last `user` message** is sent.
- `system`/`developer` messages are forwarded as an instruction prefix only when their content changes
  (`muse_forward_system: false` disables it). The prefix is `MGW_SYSTEM_PREFIX`.
- Content parts: `text`, `image_url` (data URL or public `http(s)` URL), `input_audio` (`data` base64 +
  `format`).
- `modalities: ["text", "audio"]` adds `message.audio` (`data` base64, `transcript`); `audio.format` picks
  mp3 or opus/ogg.
- Streaming sends `chat.completion.chunk` objects and ends with `data: [DONE]`. If the history settles to a
  different final text than the one streamed (second round), the rest of the final text is appended.
- `temperature`, `max_tokens`, `tools` and similar parameters are accepted and ignored; `usage` is an
  estimate (about 4 characters per token).
- `image_url` errors are explicit, with code `invalid_image_url`: "the remote server answered HTTP 404",
  "did not return an image", "cannot resolve host", "address not allowed".

`/v1/audio/speech` asks Muse to read the text aloud with voice output in the token's second chat; the
audio is Muse's voice and the `X-Muse-Spoken-Text` header carries what it read.
`/v1/audio/transcriptions` asks Muse for a verbatim transcript in the same second chat.

## Examples

```sh
BASE=https://your-host/muse-api
curl -s "$BASE/v1/chat/completions" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"muse","messages":[{"role":"user","content":[
        {"type":"text","text":"What is in this picture?"},
        {"type":"image_url","image_url":{"url":"https://example.com/photo.jpg"}}]}]}'

curl -s "$BASE/v1/audio/speech" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"muse","input":"Good morning","response_format":"mp3"}' -o speech.mp3

curl -s "$BASE/v1/audio/transcriptions" -H "Authorization: Bearer $TOKEN" -F file=@speech.mp3 -F model=muse
```

```python
from openai import OpenAI

client = OpenAI(base_url="https://your-host/muse-api/v1", api_key="mgw_...")
audio = client.audio.speech.create(model="muse", voice="alloy", input="Hello there")
audio.write_to_file("hello.mp3")
text = client.audio.transcriptions.create(model="muse", file=open("hello.mp3", "rb")).text
```

## Admin API (loopback only)

`Authorization: Bearer <admin token>` on `127.0.0.1:8791`. Use `muse-gateway-admin` instead of calling it
directly.

| Method | Path | Notes |
|---|---|---|
| GET | `/admin/health` | link, queue, active tokens |
| GET | `/admin/tokens` | list (no secrets) |
| POST | `/admin/tokens` | `{"name", "rate_per_min"?, "instructions"?}`, returns the token once |
| POST | `/admin/tokens/{id}/revoke` | revoke (the record is kept) |
| GET | `/metrics` | Prometheus |

The same listener serves the setup page under `/setup` (HTML, its own one-time sign-in; see
[setup.md](setup.md)). It is not part of the API and answers 404 once the setup is closed.
