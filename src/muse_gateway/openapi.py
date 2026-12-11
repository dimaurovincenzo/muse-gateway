"""OpenAPI 3.1 spec of the public API (served at /v1/openapi.json, UI at /v1/docs)."""

from __future__ import annotations

from aiohttp import web

from . import __version__

ERR = {
    "description": "Error (OpenAI format)",
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
}
TURN_OUT = {
    "description": "Muse answer",
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/TurnResult"}}},
}
TURN_IN_JSON = {"application/json": {"schema": {"$ref": "#/components/schemas/TurnInput"}}}


def _post(summary, desc, content, resp=None, tags=("native",)):
    return {
        "post": {
            "summary": summary,
            "description": desc,
            "tags": list(tags),
            "requestBody": {"required": True, "content": content},
            "responses": {"200": resp or TURN_OUT, "400": ERR, "401": ERR, "429": ERR, "503": ERR},
        }
    }


def spec(prefix: str = "") -> dict:
    multipart_img = {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["image"],
                "properties": {
                    "message": {"type": "string"},
                    "voice": {"type": "boolean"},
                    "image": {"type": "string", "format": "binary"},
                },
            }
        },
        **TURN_IN_JSON,
        "image/*": {"schema": {"type": "string", "format": "binary"}},
    }
    multipart_audio = {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["audio"],
                "properties": {
                    "message": {"type": "string"},
                    "voice": {"type": "boolean"},
                    "audio": {"type": "string", "format": "binary"},
                },
            }
        },
        **TURN_IN_JSON,
        "audio/*": {"schema": {"type": "string", "format": "binary"}},
    }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Muse Gateway API",
            "version": __version__,
            "description": "Use Muse from any service. Every Bearer token maps to its own Muse side chat, "
            "isolated from the owner's main chat and from every other token. Muse keeps the "
            "history server-side: the OpenAI endpoints send only the last user message.",
        },
        "servers": [{"url": prefix or "/"}],
        "security": [{"bearer": []}],
        "tags": [
            {"name": "native"},
            {"name": "openai", "description": "Compatible with OpenAI clients (base_url .../v1)"},
        ],
        "paths": {
            "/v1/health": {
                "get": {
                    "summary": "Service health",
                    "security": [],
                    "tags": ["native"],
                    "responses": {"200": {"description": "ok | degraded"}},
                }
            },
            "/v1/me": {
                "get": {
                    "summary": "Information about the calling token",
                    "tags": ["native"],
                    "responses": {"200": {"description": "token"}, "401": ERR},
                }
            },
            "/v1/chat": _post(
                "Text message, synchronous answer",
                "With voice=true the answer also includes Muse's voice.",
                TURN_IN_JSON,
            ),
            "/v1/chat/stream": _post(
                "Text message with a streamed answer (SSE)",
                "Events: queued, started, status, delta {text, append}, done (TurnResult), error.",
                {**TURN_IN_JSON, **{k: v for k, v in multipart_img.items() if k == "multipart/form-data"}},
                {"description": "text/event-stream", "content": {"text/event-stream": {}}},
            ),
            "/v1/chat/image": _post("Image input (JPEG/PNG/GIF/WebP, shrunk under 2 MiB)", "", multipart_img),
            "/v1/chat/audio": _post(
                "Audio input (any format ffmpeg reads, about 2 minutes max)",
                "Raw body: query parameters message and voice.",
                multipart_audio,
            ),
            "/v1/chat/voice": _post(
                "Voice answer from Muse",
                "Waits for the final answer (also after a second round with tools) and returns its "
                "audio. With Accept: audio/* the response body is the audio itself. "
                "Query audio_format=mp3|ogg.",
                TURN_IN_JSON,
            ),
            "/v1/chat/history": {
                "get": {
                    "summary": "History of the token's chat",
                    "tags": ["native"],
                    "parameters": [
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 100}}
                    ],
                    "responses": {"200": {"description": "items"}, "401": ERR},
                }
            },
            "/v1/files/{id}": {
                "get": {
                    "summary": "Files produced by Muse for this token (images, audio)",
                    "tags": ["native"],
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "binary"}, "404": ERR},
                }
            },
            "/v1/models": {
                "get": {
                    "summary": "List models (OpenAI)",
                    "tags": ["openai"],
                    "responses": {"200": {"description": "list with the 'muse' model"}, "401": ERR},
                }
            },
            "/v1/models/{model}": {
                "get": {
                    "summary": "Retrieve model (OpenAI)",
                    "tags": ["openai"],
                    "parameters": [{"name": "model", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "model"}, "404": ERR},
                }
            },
            "/v1/chat/completions": _post(
                "Chat completions (OpenAI)",
                "Supports stream true/false (chat.completion.chunk chunks and [DONE]), content parts text, image_url "
                "(data URL or public http/https URL) and input_audio; modalities ['text','audio'] for audio output. "
                "Only the last user message is sent; system/developer messages are forwarded as instructions only "
                "when they change (disable with muse_forward_system=false). Parameters such as temperature or "
                "max_tokens are accepted and ignored. usage is an estimate (~4 characters per token).",
                {"application/json": {"schema": {"$ref": "#/components/schemas/ChatCompletionRequest"}}},
                {
                    "description": "chat.completion or text/event-stream",
                    "content": {"application/json": {}, "text/event-stream": {}},
                },
                tags=("openai",),
            ),
            "/v1/audio/speech": _post(
                "Text-to-speech (OpenAI)",
                "Muse has no free-text TTS: it is asked to read the text with voice output, in a second "
                "chat of the token. The audio is Muse's voice; the X-Muse-Spoken-Text header carries the text it read.",
                {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["input"],
                            "properties": {
                                "model": {"type": "string"},
                                "input": {"type": "string", "maxLength": 4096},
                                "voice": {"type": "string", "description": "ignored: Muse's own voice"},
                                "response_format": {
                                    "type": "string",
                                    "enum": ["mp3", "opus", "wav", "flac", "aac", "pcm"],
                                },
                            },
                        }
                    }
                },
                {"description": "audio", "content": {"audio/mpeg": {}}},
                tags=("openai",),
            ),
            "/v1/audio/transcriptions": _post(
                "Transcription (OpenAI)",
                "Transcribed by Muse in the token's second chat.",
                {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "model": {"type": "string"},
                                "language": {"type": "string"},
                                "response_format": {"type": "string", "enum": ["json", "text"]},
                            },
                        }
                    }
                },
                {"description": "{text}", "content": {"application/json": {}}},
                tags=("openai",),
            ),
        },
        "components": {
            "securitySchemes": {
                "bearer": {"type": "http", "scheme": "bearer", "description": "Side-chat token (mgw_...)"}
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {
                            "type": "object",
                            "properties": {
                                "message": {"type": "string"},
                                "type": {"type": "string"},
                                "param": {"type": ["string", "null"]},
                                "code": {"type": "string"},
                            },
                        }
                    },
                },
                "TurnInput": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "maxLength": 32000},
                        "voice": {"type": "boolean"},
                        "image_base64": {"type": "string"},
                        "audio_base64": {"type": "string"},
                    },
                },
                "TurnResult": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "messages": {"type": "array"},
                        "final": {"type": ["object", "null"]},
                        "images": {"type": "array"},
                        "audio": {"type": ["object", "null"]},
                        "partial": {"type": "boolean"},
                        "second_round": {"type": "boolean"},
                        "timings": {"type": "object"},
                    },
                },
                "ChatCompletionRequest": {
                    "type": "object",
                    "required": ["messages"],
                    "properties": {
                        "model": {"type": "string", "default": "muse"},
                        "messages": {"type": "array"},
                        "stream": {"type": "boolean"},
                        "stream_options": {"type": "object"},
                        "modalities": {"type": "array", "items": {"type": "string"}},
                        "audio": {"type": "object", "properties": {"format": {"type": "string"}}},
                        "muse_forward_system": {"type": "boolean", "default": True},
                    },
                },
            },
        },
    }


DOCS_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Muse Gateway API</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"></head>
<body><div id="ui"></div><script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({url: "openapi.json", dom_id: "#ui"});</script></body></html>"""


async def h_spec(request: web.Request) -> web.Response:
    from .app import K_CFG

    return web.json_response(spec(request.app[K_CFG].public_prefix))


async def h_docs(request: web.Request) -> web.Response:
    return web.Response(text=DOCS_HTML, content_type="text/html")


def register(app: web.Application) -> None:
    app.router.add_get("/v1/openapi.json", h_spec)
    app.router.add_get("/v1/docs", h_docs)
