"""MuseBackend.turn against a fake LinkSession replaying a recorded real turn (tests/fixtures).

Exercises the real logic (SDK MuseTurn/_ReplyReader, quiet detection, second round, history, reconnection)
without network. Needs the musegadget package (installed in CI from the SDK repository).
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest

pytest.importorskip("musegadget")

from muse_gateway.config import Config  # noqa: E402
from muse_gateway.muse import MuseBackend, TurnRequest  # noqa: E402

FX = json.loads((Path(__file__).parent / "fixtures" / "side_chat_text_turn.json").read_text())
SID = FX["ack"]["response"]["session_id"]


class FakeLink:
    def __init__(self, events, history, ack, fail_subscribes=0):
        self.events, self.history, self.ack = events, history, ack
        self.fail_subscribes = fail_subscribes
        self.sent = []
        self.subscribed_sessions = []
        self._go = asyncio.Event()

    async def subscribe_chat(self, session_id=None, *, opened=None):
        self.subscribed_sessions.append(session_id)
        if self.fail_subscribes:
            self.fail_subscribes -= 1
            raise ConnectionError("session ended")
        opened.set()
        await self._go.wait()
        last = 0.0
        for item in self.events:
            await asyncio.sleep(max(0.0, item["t"] - last) / 4)
            last = item["t"]
            yield copy.deepcopy(item["ev"])
        await asyncio.sleep(3600)

    async def send_chat(self, message, session_id=None, *, output_modality="text", device=None):
        self.sent.append((session_id, message, output_modality))
        self._go.set()
        return copy.deepcopy(self.ack)

    async def request(self, method, path, body=b"", *, headers=None, timeout=60, service="daemon"):
        assert f"session_id={SID}" in path
        return {
            "ok": True,
            "status": 200,
            "response": {"ok": True, "result": {"chat_events": copy.deepcopy(self.history)}},
        }

    async def open_side_chat(self, session_id):
        from musegadget.link_client import SideChat

        return SideChat(session_id, True)


def backend(link, **cfg):
    b = MuseBackend(Config(text_quiet_s=0.3, voice_quiet_s=0.6, voice_linger_max_s=20, **cfg))
    resets = []

    async def get():
        return link

    b.link.get = get
    b.link.reset = lambda reason: resets.append(reason)
    b.resets = resets
    return b


def test_replayed_real_turn_returns_answer_on_side_chat():
    link = FakeLink(FX["events"], FX["history"], FX["ack"])
    deltas = []

    async def on_event(kind, data):
        if kind == "delta":
            deltas.append(data["text"])

    res = asyncio.run(backend(link).turn(SID, TurnRequest(message="Quanto fa 2+2?"), on_event))
    assert res.text == "2+2 fa 4."
    assert res.final["text"] == "2+2 fa 4."
    assert not res.partial
    assert link.sent[0][0] == SID and set(link.subscribed_sessions) == {SID}  # never the main chat (None)
    assert deltas and deltas[-1] == "2+2 fa 4."


def _second_round(events, history):
    """Adds a second round after the first one ends: announcement -> tool -> final answer."""
    evs = copy.deepcopy(events)
    base_t = evs[-1]["t"] + 6.0  # after the first round ends (times scaled 1/4 in the fake)
    seq = max(e["ev"].get("seq", 0) for e in evs) + 1
    mid = "assistant-msg-00000000-0000-4000-8000-0000000000aa"
    tpl = {"type": "event", "payload": {"session_id": SID}}

    def ev(t, name, **payload):
        nonlocal seq
        seq += 1
        e = copy.deepcopy(tpl)
        e.update({"event": name, "seq": seq})
        e["payload"].update(payload)
        evs.append({"t": t, "ev": e})

    ev(base_t, "task.status", status="running", task_id="t2")
    ev(base_t, "agent.status", activity_code="working")
    ev(base_t + 2, "delta.message_start", message_id=mid, reply_to_message_id="")
    ev(
        base_t + 2,
        "delta.text_append",
        message_id=mid,
        parent_message_id=mid,
        reply_to_message_id="",
        text="Final answer after the tool.",
    )
    ev(base_t + 2.2, "agent.status", activity_code="online")
    ev(base_t + 2.2, "delta.message_done", message_id=mid, reply_to_message_id="", status="completed")
    ev(base_t + 2.2, "task.status", status="completed", task_id="t2")
    hist = copy.deepcopy(history) + [
        {
            "event_name": "message.assistant",
            "message_id": mid,
            "display_text": "Final answer after the tool.",
            "display_text_ready": True,
        }
    ]
    return evs, hist


def test_voice_waits_for_second_round_and_takes_final_answer():
    evs, hist = _second_round(FX["events"], FX["history"])
    link = FakeLink(evs, hist, FX["ack"])
    res = asyncio.run(backend(link).turn(SID, TurnRequest(message="meteo?", voice_out=True)))
    # the second round may be absorbed by MuseTurn's grace or by the gateway's quiet wait: the final answer is what counts
    assert res.final["text"] == "Final answer after the tool."
    assert link.sent[0][2] == "voice"


def test_reconnects_when_subscription_fails_before_sending():
    link = FakeLink(FX["events"], FX["history"], FX["ack"], fail_subscribes=1)
    b = backend(link)
    res = asyncio.run(b.turn(SID, TurnRequest(message="Quanto fa 2+2?")))
    assert res.text == "2+2 fa 4."
    assert b.resets == ["subscribe"] and len(link.sent) == 1  # no double send


def test_stalled_stream_is_settled_from_history_quickly():
    """The stream stops after the first text, with no completion signal: the history settles the turn."""
    first_text = next(i for i, e in enumerate(FX["events"]) if e["ev"].get("event") == "delta.text_append")
    link = FakeLink(FX["events"][: first_text + 1], FX["history"], FX["ack"])
    b = backend(link, stall_check_s=1.0, turn_timeout_s=60)

    async def go():
        t0 = asyncio.get_running_loop().time()
        res = await b.turn(SID, TurnRequest(message="Quanto fa 2+2?"))
        return res, asyncio.get_running_loop().time() - t0

    res, took = asyncio.run(go())
    assert res.text == "2+2 fa 4." and res.recovered and not res.partial
    assert took < 10
