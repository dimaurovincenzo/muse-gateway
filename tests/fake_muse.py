"""Fake backend for tests: in-memory chats per session_id, no network."""

from __future__ import annotations

import asyncio

from muse_gateway.muse import TurnResult


class FakeMuse:
    def __init__(self, delay: float = 0.0):
        self.chats: dict[str, list[dict]] = {}
        self.delay = delay
        self.concurrent = 0
        self.max_concurrent = 0
        self.per_chat_concurrent: dict[str, int] = {}

    async def health(self):
        return {"link_up": True}

    async def probe(self):
        return True

    async def chat_exists(self, sid):
        return sid in self.chats

    async def turn(self, sid, req, on_event=None):
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        self.per_chat_concurrent[sid] = self.per_chat_concurrent.get(sid, 0) + 1
        assert self.per_chat_concurrent[sid] == 1, "two turns at once on the same chat"
        try:
            chat = self.chats.setdefault(sid, [])
            uid = f"u{len(chat)}"
            chat.append({"event_name": "message.user", "message_id": uid, "display_text": req.message})
            await asyncio.sleep(self.delay)
            seen = " | ".join(m["display_text"] for m in chat if m["event_name"] == "message.user")
            reply = f"[{req.kind}{'+voice' if req.voice_out else ''}] seen: {seen}"
            if on_event:
                await on_event("delta", {"text": reply[:5], "append": reply[:5]})
                await on_event("delta", {"text": reply, "append": reply[5:]})
            aid = f"a{len(chat)}"
            chat.append({"event_name": "message.assistant", "message_id": aid, "display_text": reply})
            return TurnResult(
                text=reply,
                messages=[{"id": aid, "text": reply}],
                final={"id": aid, "text": reply},
                user_message_ids=[uid],
                t_ack=0.01,
                t_first=0.02,
                t_done=0.03,
            )
        finally:
            self.concurrent -= 1
            self.per_chat_concurrent[sid] -= 1

    async def history_raw(self, sid, limit):
        return self.chats.get(sid, [])[-limit:]

    async def tts(self, message_id):
        return b"ID3" + b"\x00" * 2000

    async def fetch(self, path):
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
